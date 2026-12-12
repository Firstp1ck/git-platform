import re

from django.db import transaction
from django.db.models import Prefetch

from . import reviews
from .access import permissions, reauthorize
from .api import endpoint, fields
from .collaboration import (
    DISCUSSION_LIMIT,
    message_data,
    positive,
    record,
    replay,
    set_state,
    submission,
    validate_body,
)
from .errors import Limit, Problem, invalid, missing
from .inbox import notify
from .models import Reply, ReviewThread

HUNK = re.compile(r"^@@ -([0-9]+)(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@")


def excerpt(text, side, line):
    current = None
    for row in text.split("\n"):
        if match := HUNK.match(row):
            current = int(match[1 if side == "old" else 2])
        elif current is not None and row.startswith((" ", "-" if side == "old" else "+")):
            if current == line:
                if len(row) - 1 > 1000:
                    raise Limit()
                return row[1:]
            current += 1
    raise invalid("Select a line in the displayed patch.")


def anchor(repo, pull, data):
    revision = reviews.reviewed(repo, pull, data)
    path = data["path"]
    patch = reviews.revision_patch(repo, revision, path)
    if len(path.encode()) > 1024:
        raise Limit()
    if patch["kind"] != "text" or data["side"] not in ("old", "new"):
        raise invalid("Select the old or new side of a text patch.")
    line = positive(data["line"])
    validate_body(data["body"])
    return {
        **data,
        **revision,
        "line": line,
        "excerpt": excerpt(patch["text"], data["side"], line),
    }


def thread_data(thread, replies):
    return {
        **message_data(thread),
        "base_oid": thread.base_oid,
        "head_oid": thread.head_oid,
        "merge_base_oid": thread.merge_base_oid,
        "path": thread.path,
        "side": thread.side,
        "line": thread.line,
        "excerpt": thread.excerpt,
        "state": thread.state,
        "replies": [message_data(reply) for reply in replies],
    }


def check_capacity(pull):
    if (
        pull.reviewthread_set.count() + Reply.objects.filter(thread__pull=pull).count()
        >= DISCUSSION_LIMIT
    ):
        raise Limit()


def create(repo, pull, user, **data):
    check_capacity(pull)
    thread = pull.reviewthread_set.create(author=user, **data)
    notify(repo, "thread", pull, thread, thread)
    return thread_data(thread, [])


def authorized_replay(actor, repo, attempt):
    with transaction.atomic():
        reauthorize(actor, repo, "can_collaborate")
        return replay(attempt)


@endpoint("GET", "POST")
def threads(request, repo, number):
    if request.method == "GET":
        fields(request)
        pull = reviews.get_pull(repo, number)
        replies = Reply.objects.select_related("author").order_by("pk")
        roots = (
            pull.reviewthread_set.select_related("author")
            .prefetch_related(Prefetch("reply_set", queryset=replies))
            .order_by("pk")
        )
        return {"items": [thread_data(root, root.reply_set.all()) for root in roots]}

    attempt, data = submission(request, "path", "side", "line", "base_oid", "head_oid", "body")
    previous = authorized_replay(request.principal, repo, attempt)
    if previous is not None:
        return previous
    pull = reviews.get_pull(repo, number)
    try:
        verified = anchor(repo, pull, data)
    except Problem:
        # A concurrent retry can commit before the tips move.
        previous = authorized_replay(request.principal, repo, attempt)
        if previous is not None:
            return previous
        raise
    with transaction.atomic():
        repo = reauthorize(request.principal, repo, "can_collaborate")
        return record(attempt, create, repo, pull, request.user, **verified)


def get_thread(repo, number, thread_id):
    try:
        return ReviewThread.objects.select_related("pull__author", "author").get(
            pull__repo=repo, pull__number=number, pk=thread_id
        )
    except ReviewThread.DoesNotExist:
        raise missing() from None


def reply(repo, number, thread_id, user, body):
    thread = get_thread(repo, number, thread_id)
    validate_body(body)
    check_capacity(thread.pull)
    note = thread.reply_set.create(author=user, body=body)
    notify(repo, "reply", thread.pull, note, thread)
    return message_data(note)


@endpoint("POST", atomic_post=True)
def replies(request, repo, number, thread_id):
    attempt, data = submission(request, "body")
    return record(attempt, reply, repo, number, thread_id, request.user, **data)


@endpoint("POST", atomic_post=True)
def state(request, repo, number, thread_id):
    thread = get_thread(repo, number, thread_id)
    if thread.author_id != request.user.pk and not permissions(request.principal, repo).can_push:
        raise Problem(403, "forbidden", "Only the thread author or a writer can change its state.")
    attempt, data = submission(request, "state")
    return record(attempt, set_state, thread, data["state"], ("open", "resolved"))
