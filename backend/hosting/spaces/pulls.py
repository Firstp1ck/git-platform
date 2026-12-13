import time
from types import SimpleNamespace

from django.db import transaction

from .. import reviews
from ..access import forbidden
from ..api import endpoint, fields, positive, read_snapshot
from ..browse import decode
from ..collaboration import replay, submission
from ..errors import LIST_LIMIT, PREVIEW_LIMIT, Limit, Problem, bounded, invalid, missing
from ..git import HTTP_TIMEOUT, budget, git
from ..publication import Conflict, locked
from . import access, journal, policy


def lookup(space, number):
    row = space.spacepull_set.select_related("author").filter(number=number).first()
    if not row:
        raise missing()
    return row


def summary(pull):
    return dict(
        number=pull.number,
        title=pull.title,
        author=pull.author.username,
        base=pull.base,
        head=pull.head,
        state=pull.state,
        generation=pull.generation,
        created_at=pull.created_at,
    )


def comment(row):
    return dict(
        id=row.number,
        author=row.author.username,
        body=row.body,
        action=row.action,
        generation=row.generation,
        base_oid=row.base_oid,
        head_oid=row.head_oid,
        created_at=row.created_at,
    )


def comparison(space, pull):
    try:
        rev = reviews.comparison(space, pull.base, pull.head)
    except Problem as error:
        if error.code != "comparison_unavailable":
            raise
        return dict(base_oid=None, head_oid=None, files=[], patch=None)
    paths = list(reviews.changes(space, rev))
    patch = git(
        *reviews.DIFF, rev["merge_base_oid"], rev["head_oid"], "--", repo=space, limit=PREVIEW_LIMIT
    )
    return dict(
        base_oid=rev["base_oid"], head_oid=rev["head_oid"], files=paths, patch=decode(patch)
    )


@endpoint("GET")
def detail(request, repo, name, number):
    fields(request)
    actor = request.principal
    space = access.current(actor, repo, name)
    with locked(space):
        pull = lookup(space, number)
        diff = comparison(space, pull)
        with read_snapshot():
            access.current(actor, repo, name)
            comments = pull.spacecomment_set.select_related("author").order_by("number")
            return dict(
                **summary(pull),
                body=pull.body,
                **diff,
                comments=bounded([comment(row) for row in comments[: LIST_LIMIT + 1]]),
            )


@endpoint("GET", "POST", post=None)
def collection(request, repo, name):
    if request.method == "GET":
        fields(request)
        with read_snapshot():
            space = access.current(request.principal, repo, name)
            rows = space.spacepull_set.select_related("author").order_by("-number")
            return {"items": bounded([summary(p) for p in rows[: LIST_LIMIT + 1]])}
    attempt, data = submission(
        request, "version", "base", "head", "base_oid", "head_oid", "title", "body"
    )
    return write(request.principal, repo, name, None, attempt, data)


@endpoint("POST", post=None)
def actions(request, repo, name, number):
    attempt, data = submission(
        request, "version", "generation", "base_oid", "head_oid", "action", "body"
    )
    return write(request.principal, repo, name, number, attempt, data)


def revision_changed():
    return Problem(409, "revision_changed", "Review the current pull request and both tips.")


def authorize(actor, repo, name, number, action):
    minimum = (
        "contributor"
        if not number or action in ("close", "reopen")
        else "manager"
        if action == "merge"
        else "reviewer"
    )
    space = access.current(actor, repo, name, minimum)
    pull = lookup(space, number) if number else None
    if pull:
        if action in ("approve", "request_changes") and pull.author_id == actor.user.pk:
            raise forbidden()
        if action in ("close", "reopen") and pull.author_id != actor.user.pk:
            access.require(space, actor.user, "manager")
    return space, pull


def mergeable(space, pull, data):
    if space.spacerule_set.filter(active=True, branch=pull.base).exists():
        raise policy.conflict("Pause publication on the private destination first.")
    decisions = {}
    for row in (
        pull.spacecomment_set.filter(
            generation=pull.generation, base_oid=data["base_oid"], head_oid=data["head_oid"]
        )
        .exclude(action="comment")
        .order_by("number")
    ):
        decisions[row.author_id] = row.action
    if "request_changes" in decisions.values():
        raise policy.conflict("Resolve outstanding requests for changes.")


def write(actor, repo, name, number, attempt, data):
    action = data.get("action", "create")
    space, pull = authorize(actor, repo, name, number, action)
    with locked(space) as work, budget(time.monotonic() + HTTP_TIMEOUT, (work.fd,)):
        with read_snapshot():
            space, pull = authorize(actor, repo, name, number, action)
            if saved := replay(attempt):
                return saved
            access.settled(space)
            access.check_version(space, data["version"])
        if pull:
            if action not in ("close", "reopen", "merge", "comment", "approve", "request_changes"):
                raise invalid()
            if positive(data["generation"]) != pull.generation or pull.state != (
                "closed" if action == "reopen" else "open"
            ):
                raise revision_changed()
            if (
                len(data["body"]) > 16000
                or (action in ("comment", "request_changes") and not data["body"].strip())
                or (action in ("close", "reopen", "merge") and data["body"])
            ):
                raise invalid()
            base, head = pull.base, pull.head
        else:
            reviews.validate_pull(data)
            base, head = policy.branch(data["base"]), policy.branch(data["head"])
        if not space.provisioned:
            raise invalid()
        rev = reviews.comparison(space, base, head, creating=not number, pins=data)
        if not number and not reviews.changes(space, rev):
            raise invalid("The comparison has no changes.")
        if action == "merge":
            mergeable(space, pull, data)
            merge = SimpleNamespace(
                method="merge",
                pull=pull,
                pk=pull.generation,
                base_oid=rev["base_oid"],
                head_oid=rev["head_oid"],
            )
            try:
                body = journal.merge_pack(work, merge, rev)
            except Conflict:
                raise policy.conflict("Resolve the merge conflict first.") from None
        with transaction.atomic():
            space, pull = authorize(actor, repo, name, number, action)
            if saved := replay(attempt):
                return saved
            access.check_version(space, data["version"])
            if action == "merge":
                mergeable(space, pull, data)
                update = journal.record(
                    space.repo,
                    space,
                    actor.user,
                    access.identity(actor),
                    base,
                    rev["base_oid"],
                    merge.candidate_oid,
                    body,
                    [merge.candidate_oid],
                    merge=pull,
                    submission=dict(
                        request_id=str(attempt.request_id),
                        endpoint=attempt.endpoint,
                        payload_digest=attempt.payload_digest,
                    ),
                )
            else:
                if not number:
                    rows = space.spacepull_set
                    if rows.count() >= LIST_LIMIT:
                        raise Limit()
                    pull = rows.create(
                        number=access.number(rows),
                        author=actor.user,
                        base=base,
                        head=head,
                        title=data["title"],
                        body=data["body"],
                    )
                elif action in ("close", "reopen"):
                    pull.state = "open" if action == "reopen" else "closed"
                    pull.generation += int(action == "reopen")
                    pull.save(update_fields=["generation", "state"])
                else:
                    if pull.spacecomment_set.count() >= LIST_LIMIT:
                        raise Limit()
                    space.spacecomment_set.create(
                        number=access.number(space.spacecomment_set),
                        author=actor.user,
                        pull=pull,
                        action=action,
                        body=data["body"],
                        generation=pull.generation,
                        base_oid=rev["base_oid"],
                        head_oid=rev["head_oid"],
                    )
                access.audit(
                    space, actor.user, action.title(), f"Private pull request {pull.number}."
                )
                return access.receipt(attempt, {"ok": True} if number else {"number": pull.number})
        journal.finish(update)
        return {"ok": True}
