from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from .access import accessible, forbidden, permissions
from .actions import events as actions_events
from .api import endpoint, fields, newest, optional_fields, positive, submission_data
from .collaboration import cursor, record, submission, validate_body
from .errors import Limit, Problem, invalid, missing
from .inbox import deliver
from .models import CommunityNotice, Discussion, DiscussionReply
from .participation import configuration, eligible, require_post, visibility_changed
from .workflows import version

CATEGORIES = ("general", "ideas", "qna")
STATES = ("open", "closed")
PAGE = 25


def boolean(text):
    if text not in ("true", "false"):
        raise invalid()
    return text == "true"


def configure(config, data):
    outside = boolean(data["outside"])
    if version(data["version"]) != config.version:
        raise Problem(409, "community_changed", "Refresh the community settings.")
    if config.outside != outside:
        config.outside = outside
        config.version += 1
        config.save()
    return {"ok": True}


@endpoint("GET", "POST", post="can_administer", atomic_read=True, atomic_post=True)
def settings(request, repo):
    config = configuration(repo)
    if request.method == "POST":
        attempt, data = submission(request, "outside", "version")
        return record(attempt, configure, config, data)
    fields(request)
    access = permissions(request.principal, repo)
    proposer = eligible(request.principal, repo, config)
    return dict(
        outside=config.outside,
        version=config.version,
        visibility=repo.visibility,
        visibility_version=repo.visibility_version,
        can_administer=access.can_administer,
        can_post=access.can_collaborate or proposer,
        can_propose=proposer,
    )


@endpoint("GET", atomic_read=True)
def inbox(request):
    actor = request.principal
    rows = CommunityNotice.objects.filter(
        Q(topic=None) | Q(topic__hidden=False),
        Q(reply=None) | Q(reply__hidden=False),
        recipient=actor.user,
        repo__in=accessible(actor, include_public=True),
    ).select_related("actor")

    def serialize(row):
        return dict(
            id=row.pk,
            repo_id=row.repo_id,
            number=row.number,
            kind=row.kind,
            actor=row.actor.username,
            created_at=row.created_at,
        )

    return newest(rows, cursor(request), serialize, page_size=PAGE)


def topics(repo):
    return repo.discussion_set.select_related("author").annotate(replies=Count("messages"))


def summary(row):
    return dict(
        number=row.number,
        category=row.category,
        title=None if row.hidden else row.title,
        author=row.author.username,
        created_at=row.created_at,
        state=row.state,
        version=row.version,
        hidden=row.hidden,
        replies=row.replies,
        answer_id=row.answer_id,
    )


def message(row):
    return {
        **submission_data(row),
        "id": row.pk,
        "hidden": row.hidden,
        "body": None if row.hidden else row.body,
    }


def find(rows, number):
    topic = rows.filter(number=number).first()
    if not topic:
        raise missing()
    return topic


@endpoint("GET", atomic_read=True)
def detail(request, repo, number):
    fields(request)
    topic = find(topics(repo), number)
    actor = request.principal
    rights = permissions(actor, repo)
    can_reply = (
        not topic.hidden
        and topic.state == "open"
        and (rights.can_collaborate or eligible(actor, repo))
    )
    return dict(
        **summary(topic),
        body=None if topic.hidden else topic.body,
        messages=[]
        if topic.hidden
        else [message(row) for row in topic.messages.select_related("author").order_by("pk")],
        can_reply=can_reply,
        can_answer=can_reply
        and topic.category == "qna"
        and (rights.can_push or topic.author_id == actor.user.pk),
        can_moderate=rights.can_push,
    )


def listing(request, repo):
    data = optional_fields(request, optional=("category", "state", "q", "before"))
    rows = topics(repo)
    for key, allowed in (("category", CATEGORIES), ("state", STATES)):
        if key in data:
            if data[key] not in allowed:
                raise invalid()
            rows = rows.filter(**{key: data[key]})
    if "q" in data:
        q = data["q"].strip()
        if not 1 <= len(q) <= 100:
            raise invalid()
        rows = rows.filter(hidden=False, title__icontains=q)
    if "before" in data:
        rows = rows.filter(number__lt=positive(data["before"]))
    result = list(rows.order_by("-number")[: PAGE + 1])
    return dict(
        items=[summary(row) for row in result[:PAGE]],
        next=result[PAGE - 1].number if len(result) > PAGE else None,
    )


def unavailable():
    return Problem(409, "discussion_unavailable", "This action is unavailable on this discussion.")


def post(repo, actor, data, topic=None):
    validate_body(data["body"])
    if version(data["visibility_version"]) != repo.visibility_version:
        raise visibility_changed()
    recent = dict(author=actor, created_at__gte=timezone.now() - timedelta(hours=1))
    if (
        repo.discussion_set.filter(**recent).count()
        + DiscussionReply.objects.filter(topic__repo=repo, **recent).count()
        >= 50
    ):
        raise Limit()
    if topic:
        if topic.hidden or topic.state != "open":
            raise unavailable()
        if topic.messages.count() >= 100:
            raise Limit()
        reply = topic.messages.create(author=actor, body=data["body"])
        deliver(
            repo,
            "discussion_reply",
            topic.number,
            actor,
            repo.owner_id,
            topic.author_id,
            topic=topic,
            reply=reply,
        )
        actions_events.capture_sql_event(
            repo,
            "discussion_comment",
            "created",
            f"discussion_reply:{reply.pk}",
            actor=actor,
            payload={"discussion_number": topic.number, "reply_id": reply.pk},
        )
        return {"id": reply.pk}
    if data["category"] not in CATEGORIES or not data["title"].strip() or len(data["title"]) > 200:
        raise invalid()
    count = repo.discussion_set.count()
    if count >= 1000:
        raise Limit()
    topic = Discussion.objects.create(
        repo=repo,
        author=actor,
        category=data["category"],
        title=data["title"],
        body=data["body"],
        number=count + 1,
    )
    deliver(repo, "discussion", topic.number, actor, repo.owner_id, topic=topic)
    actions_events.capture_sql_event(
        repo,
        "discussion",
        "created",
        f"discussion:{topic.pk}:created",
        actor=actor,
        payload={"discussion_number": topic.number, "category": topic.category, "title": topic.title},
    )
    return {"number": topic.number}


@endpoint("GET", "POST", post=None, atomic_post=True, atomic_read=True)
def discussions(request, repo):
    if request.method == "GET":
        return listing(request, repo)
    require_post(request.principal, repo)
    attempt, data = submission(request, "category", "title", "body", "visibility_version")
    return record(attempt, post, repo, request.user, data)


@endpoint("POST", post=None, atomic_post=True)
def replies(request, repo, number):
    require_post(request.principal, repo)
    topic = find(repo.discussion_set, number)
    attempt, data = submission(request, "body", "visibility_version")
    return record(attempt, post, repo, request.user, data, topic)


def edit(repo, user, topic, action, data):
    reply_id = positive(data["reply_id"]) if data.get("reply_id") else None
    if action == "state" and data["state"] not in STATES:
        raise invalid()
    if action == "moderate":
        hidden = boolean(data["hidden"])
    if version(data["version"]) != topic.version:
        raise Problem(
            409, "discussion_changed", "This discussion changed. Refresh it before trying again."
        )
    if topic.hidden and (action != "moderate" or reply_id or hidden):
        raise unavailable()
    if action == "answer" and (topic.category != "qna" or topic.state != "open"):
        raise unavailable()
    reply = None
    if reply_id:
        reply = topic.messages.filter(pk=reply_id).first()
        if not reply:
            raise missing()
    if action == "answer":
        if reply and reply.hidden:
            raise unavailable()
        if topic.answer_id == reply_id:
            return {"ok": True}
        topic.answer = reply
    elif action == "state":
        if topic.state == data["state"]:
            return {"ok": True}
        topic.state = data["state"]
    elif reply:
        if reply.hidden != hidden:
            reply.hidden = hidden
            reply.save(update_fields=["hidden"])
        return {"ok": True}
    else:
        if topic.hidden == hidden:
            return {"ok": True}
        topic.hidden = hidden
        topic.answer = None
    topic.version += 1
    topic.save(update_fields=["version", "state", "hidden", "answer"])
    if action == "answer" and reply:
        deliver(repo, "answer", topic.number, user, reply.author_id, topic=topic, reply=reply)
    return {"ok": True}


@endpoint("POST", post=None, atomic_post=True)
def answer(request, repo, number):
    require_post(request.principal, repo)
    topic = find(repo.discussion_set, number)
    if topic.author_id != request.user.pk and not permissions(request.principal, repo).can_push:
        raise forbidden()
    attempt, data = submission(request, "reply_id", "version")
    return record(attempt, edit, repo, request.user, topic, "answer", data)


@endpoint("POST", post="can_push", atomic_post=True)
def control(request, repo, number, action):
    topic = find(repo.discussion_set, number)
    keys = ("state",) if action == "state" else ("reply_id", "hidden")
    attempt, data = submission(request, "version", *keys)
    return record(attempt, edit, repo, request.user, topic, action, data)
