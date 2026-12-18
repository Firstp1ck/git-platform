from django.db import connection

from . import events
from .actions import events as actions_events
from .api import Projection, endpoint, fields, items
from .collaboration import (
    DISCUSSION_LIMIT,
    message_data,
    positive,
    record,
    set_state,
    submission,
    validate_body,
)
from .errors import LIST_LIMIT, Limit, Problem, invalid, missing
from .inbox import notify
from .models import Issue, IssueBlock, IssuePull
from .reviews import get_pull

ISSUE_FIELDS = {
    "number": "number",
    "title": "title",
    "author": "author__username",
    "created_at": "created_at",
    "state": "state",
    "parent": "parent__number",
}


def summaries(repo):
    return repo.issue_set.select_related("author", "parent").order_by("-number")


def summary(issue):
    return {
        "number": issue.number,
        "title": issue.title,
        "author": issue.author.username,
        "created_at": issue.created_at,
        "state": issue.state,
        "parent": issue.parent.number if issue.parent else None,
    }


def get_issue(repo, number):
    try:
        return summaries(repo).get(number=number)
    except Issue.DoesNotExist:
        raise missing() from None


def validate_issue(title, body):
    if not title.strip() or len(title) > 200:
        raise invalid("Enter a title of 1–200 characters.")
    validate_body(body, required=False)


def create(repo, user, title, body, *, declared=False):
    validate_issue(title, body)
    count = repo.issue_set.count()
    if count >= LIST_LIMIT:
        raise Limit()
    issue = repo.issue_set.create(author=user, number=count + 1, title=title, body=body)
    notify(repo, "issue", issue, issue)
    if not declared:
        events.capture(repo.pk, "issue.opened", issue.number)
        actions_events.capture_sql_event(
            repo,
            "issues",
            "opened",
            f"issue:{issue.pk}:opened",
            actor=user,
            payload={"issue_number": issue.number, "title": issue.title},
        )
    return summary(issue)


@endpoint("GET", "POST", atomic_post=True)
def issues(request, repo):
    if request.method == "GET":
        if request.META.get("QUERY_STRING"):
            return Projection.parse(request, ISSUE_FIELDS).values(
                repo.issue_set, "number", ISSUE_FIELDS
            )
        return items(summaries(repo), summary)
    attempt, data = submission(request, "title", "body")
    return record(attempt, create, repo, request.user, **data)


@endpoint("GET")
def pull_issues(request, repo, number):
    fields(request)
    pull = get_pull(repo, number)
    return items(summaries(repo).filter(issuepull__pull=pull), summary)


def numbers(query):
    return list(query.order_by("number").values_list("number", flat=True))


@endpoint("GET")
def detail(request, repo, number):
    fields(request)
    issue = get_issue(repo, number)
    comments = issue.issuecomment_set.select_related("author").order_by("pk")
    return {
        **summary(issue),
        "body": issue.body,
        "comments": [message_data(row) for row in comments],
        "children": numbers(repo.issue_set.filter(parent=issue)),
        "blocks": numbers(repo.issue_set.filter(blocked_by__source=issue)),
        "blocked_by": numbers(repo.issue_set.filter(blocks__target=issue)),
        "pulls": numbers(repo.pull_set.filter(issuepull__issue=issue)),
    }


def comment(repo, number, user, body):
    issue = get_issue(repo, number)
    validate_body(body)
    if issue.issuecomment_set.count() >= DISCUSSION_LIMIT:
        raise Limit()
    note = issue.issuecomment_set.create(author=user, body=body)
    notify(repo, "issue_comment", issue, note)
    actions_events.capture_sql_event(
        repo,
        "issue_comment",
        "created",
        f"issue_comment:{note.pk}",
        actor=user,
        payload={"issue_number": issue.number, "comment_id": note.pk},
    )
    return message_data(note)


@endpoint("POST", atomic_post=True)
def comments(request, repo, number):
    attempt, data = submission(request, "body")
    return record(attempt, comment, repo, number, request.user, **data)


def change_state(repo, number, state, *, actor=None, request_id=""):
    issue = get_issue(repo, number)
    prev = issue.state
    res = set_state(issue, state, ("open", "closed"))
    if prev != state:
        action = "closed" if state == "closed" else "reopened"
        actions_events.capture_sql_event(
            repo,
            "issues",
            action,
            f"issue:{issue.pk}:{action}:{request_id or state}",
            actor=actor,
            payload={"issue_number": issue.number, "state": state},
        )
    return res


@endpoint("POST", post="can_push", atomic_post=True)
def state(request, repo, number):
    attempt, data = submission(request, "state")
    return record(
        attempt,
        change_state,
        repo,
        number,
        actor=request.user,
        request_id=str(attempt.request_id),
        **data,
    )


def conflict():
    return Problem(
        409, "relationship_conflict", "This relationship conflicts with the issue graph."
    )


def change_parent(issue, target, add):
    if add:
        if issue.parent_id and issue.parent_id != target.pk:
            raise conflict()
        parents = dict(Issue.objects.filter(repo_id=issue.repo_id).values_list("id", "parent_id"))
        ancestor = target.pk
        while ancestor is not None:
            if ancestor == issue.pk or ancestor not in parents:
                raise conflict()
            ancestor = parents.pop(ancestor)
        issue.parent = target
    elif issue.parent_id == target.pk:
        issue.parent = None
    else:
        return
    issue.save(update_fields=["parent"])


def change_block(issue, target, add):
    if not add:
        IssueBlock.objects.filter(source=issue, target=target).delete()
        return
    # UNION visits each reachable issue once, even in a densely linked DAG.
    # Traverse indexed outgoing edges without loading up to 499,500 rows.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH RECURSIVE reachable(id) AS (
                SELECT %s
                UNION
                SELECT edge.target_id FROM hosting_issueblock edge
                JOIN reachable ON edge.source_id = reachable.id
            )
            SELECT 1 FROM reachable WHERE id = %s LIMIT 1
            """,
            [target.pk, issue.pk],
        )
        if cursor.fetchone():
            raise conflict()
    IssueBlock.objects.get_or_create(source=issue, target=target)


def link(repo, number, kind, target, action):
    if kind not in ("parent", "blocks", "pull") or action not in ("add", "remove"):
        raise invalid()
    issue = get_issue(repo, number)
    target_number = positive(target)
    add = action == "add"
    if kind == "pull":
        pull = get_pull(repo, target_number)
        if add:
            IssuePull.objects.get_or_create(issue=issue, pull=pull)
        else:
            IssuePull.objects.filter(issue=issue, pull=pull).delete()
    else:
        other = get_issue(repo, target_number)
        if other == issue:
            raise conflict()
        if kind == "parent":
            change_parent(issue, other, add)
        else:
            change_block(issue, other, add)
    return {"ok": True}


@endpoint("POST", post="can_push", atomic_post=True)
def links(request, repo, number):
    attempt, data = submission(request, "kind", "target", "action")
    return record(attempt, link, repo, number, **data)
