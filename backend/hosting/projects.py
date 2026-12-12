from .access import auth_required, forbidden, permissions
from .api import endpoint, fields, items
from .collaboration import optional_fields, positive, record, submission
from .errors import Limit, Problem, invalid, missing
from .membership import ensure_space
from .models import Card


def create(repo, name):
    if not name.strip() or len(name) > 80:
        raise invalid()
    if repo.project_set.filter(name=name).exists():
        raise Problem(409, "project_exists", "Choose a different project name.")
    if repo.project_set.count() >= 100:
        raise Limit()
    return {"id": repo.project_set.create(name=name).pk}


@endpoint("GET", "POST", post="can_push", atomic_post=True, atomic_read=True)
def projects(request, repo):
    if request.method == "GET":
        fields(request)
        return {"items": list(repo.project_set.order_by("pk").values("id", "name"))}
    attempt, data = submission(request, "name")
    return record(attempt, create, repo, **data)


def targets(repo, kind, lifecycle=False):
    if kind == "issue":
        return repo.issue_set.only("number", "title", "state")
    if kind == "pull":
        if lifecycle:
            return repo.pull_set.select_related("lifecycle").only(
                "number", "title", "lifecycle__state"
            )
        return repo.pull_set.only("number", "title")
    raise invalid()


def target_data(kind, row, lifecycle=False):
    return {
        "kind": kind,
        "number": row.number,
        "title": row.title,
        "state": row.state if kind == "issue" else row.lifecycle.state if lifecycle else "open",
    }


def options(request, *keys):
    data = optional_fields(request, *keys, optional=("lifecycle",))
    if data.get("lifecycle", "1") != "1":
        raise invalid()
    return data, "lifecycle" in data


@endpoint("GET", atomic_read=True)
def picker(request, repo):
    if request.principal.user is None:
        raise auth_required()
    if not permissions(request.principal, repo).can_push:
        raise forbidden()
    data, lifecycle = options(request, "kind")
    kind = data["kind"]
    return items(
        targets(repo, kind, lifecycle).order_by("-number"),
        lambda row: target_data(kind, row, lifecycle),
    )


def get_project(repo, project_id):
    project = repo.project_set.filter(pk=project_id).first()
    if not project:
        raise missing()
    return project


@endpoint("GET", atomic_read=True)
def board(request, repo, project_id):
    _, lifecycle = options(request)
    project = get_project(repo, project_id)
    cards = project.card_set.select_related("issue", "pull__lifecycle").only(
        "pull__lifecycle__state",
        "column",
        "issue__title",
        "issue__number",
        "issue__state",
        "pull__title",
        "pull__number",
    )
    rows = []
    for card in cards:
        target = (
            target_data("issue", card.issue)
            if card.issue_id
            else target_data("pull", card.pull, lifecycle)
        )
        rows.append({**target, "column": card.column})
    rows.sort(
        key=lambda item: (Card.Column.values.index(item["column"]), item["kind"], item["number"])
    )
    return {"id": project.pk, "name": project.name, "items": rows}


def move(repo, project_id, kind, number, column):
    project = get_project(repo, project_id)
    target = targets(repo, kind).filter(number=positive(number)).first()
    if target is None:
        raise missing()
    cards = project.card_set
    current = cards.filter(**{kind: target})
    if column == "none":
        current.delete()
    elif column not in Card.Column.values:
        raise invalid()
    elif not current.update(column=column):
        ensure_space(cards)
        cards.create(column=column, **{kind: target})
    return {"ok": True}


@endpoint("POST", post="can_push", atomic_post=True)
def change(request, repo, project_id):
    attempt, data = submission(request, "kind", "number", "column")
    return record(attempt, move, repo, project_id, **data)
