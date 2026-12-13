"""Receipt-backed mirror controls. HTTP requests never start a transfer."""

import re
from uuid import UUID

from django.db import transaction

from .. import access, collaboration, membership, workflows
from ..api import endpoint, fields, read_snapshot
from ..errors import Limit, Problem, invalid, missing
from ..models import Mirror
from . import connections, refs

CONNECT = ("url", "revision", "username", "token")
CREATE = (
    "repository",
    "mode",
    "mode_version",
    "visibility_version",
    "direction",
    "remote",
    *CONNECT,
    "branches",
    "tags",
    "policy",
    "interval",
    "on_push",
    "confirm",
)
CONTROLS = {
    "approve": ("version", "digest", "confirm"),
    "reconnect": ("version", *CONNECT, "confirm"),
    "preview": ("version",),
    "sync": ("version",),
    "pause": ("version",),
    "remove": ("version",),
}
STATES = {
    "approve": ("review",),
    "reconnect": ("paused",),
    "preview": ("review", "paused"),
    "sync": ("active",),
}
SHA = r"[0-9a-f]{64}"


def changed():
    return Problem(409, "mirror_changed", "Refresh the mirror and review the latest changes.")


def unavailable():
    return Problem(409, "mirror_unavailable", "Check the mirror state and direction.")


def rotated():
    return Problem(409, "destination_changed", "Check the connection and confirm it again.")


def version(value, *, zero=False):
    number = workflows.version(value)
    if number > connections.SAFE_INTEGER or (not zero and not number):
        raise invalid()
    return number


def connection_fields(data, operator):
    try:
        connections.endpoint(data["url"], custom=not operator)
    except ValueError:
        raise invalid() from None
    if (
        not connections.credentials(data["username"], data["token"])
        or operator
        and (data["username"] or not re.fullmatch(SHA, data["revision"]))
        or not operator
        and data["revision"]
    ):
        raise invalid()


def connect(link, data, created):
    if link.url != data["url"]:
        raise rotated()
    if link.remote:
        link.revision = data["revision"]
        if not connections.resolve(link):
            raise rotated()
    else:
        try:
            connections.register(link, data["username"], data["token"], created)
        except connections.CONFIG_ERRORS:
            raise rotated() from None


def identity(repo):
    return dict(
        repository=f"{repo.owner.username}/{repo.name}",
        mode=repo.mode_record.mode,
        mode_version=repo.mode_record.version,
        visibility_version=repo.visibility_version,
    )


def create(repo, data, created, retired):
    names = [] if data["branches"] == "*" else data["branches"].split(",")
    remote = data["remote"]
    direction = data["direction"]
    policy = data["policy"]
    connection_fields(data, bool(remote))
    if (
        remote
        and not re.fullmatch(workflows.NAME, remote)
        or data["mode"] not in ("private", "public", "hybrid")
        or not re.fullmatch(f"{access.SLUG}/{access.SLUG}", data["repository"])
        or direction not in ("pull", "push")
        or policy not in ("exact", "preserve")
        or data["confirm"] != ("new" if policy == "exact" else "preview")
        or any(data[key] not in ("yes", "no") for key in ("tags", "on_push"))
        or data["interval"] not in ("0", "3600", "21600", "86400")
        or len(set(names)) != len(names)
        or any(
            not refs.valid(name) or name.startswith("-") or name == "HEAD" or re.search(r"\s", name)
            for name in names
        )
    ):
        raise invalid()
    expected = dict(
        repository=data["repository"],
        mode=data["mode"],
        mode_version=version(data["mode_version"]),
        visibility_version=version(data["visibility_version"], zero=True),
    )
    if len(names) > 32 or any(len(name.encode()) > 255 for name in names):
        raise Limit()
    if expected != identity(repo):
        raise changed()
    if direction == "pull" and (data["on_push"] == "yes" or expected["mode"] == "hybrid"):
        raise unavailable()
    links = repo.mirror_set.exclude(state="removed")
    if links.exclude(direction=direction).exists():
        raise unavailable()
    link = Mirror(
        repo=repo,
        owner=repo.owner,
        mode=expected["mode"],
        mode_version=expected["mode_version"],
        store=repo.mode_record.store,
        visibility_version=expected["visibility_version"],
        remote=remote,
        url=data["url"],
        canonical=data["url"].removesuffix(".git"),
        direction=direction,
        branches=sorted(names),
        policy=policy,
        tags=data["tags"] == "yes",
        interval=int(data["interval"]),
        on_push=data["on_push"] == "yes",
    )
    connect(link, data, created)
    if links.filter(canonical=link.canonical).exists():
        raise Problem(409, "mirror_exists", "This repository already has a mirror at that URL.")
    if links.count() >= (1 if direction == "pull" else 8):
        raise Limit()
    link.save(force_insert=True)
    membership.log(repo, repo.owner, "Add mirror", str(link.pk))
    return {"id": link.pk}


def control(repo, data, created, retired, *, mirror_id, action):
    number = version(data["version"])
    if action == "approve" and (
        not re.fullmatch(SHA, data["digest"]) or data["confirm"] not in ("sync", "exact")
    ):
        raise invalid()
    if action == "reconnect":
        connection_fields(data, bool(data["revision"]))
        if data["confirm"] != "preview":
            raise invalid()
    link = repo.mirror_set.exclude(state="removed").filter(pk=mirror_id).first()
    if not link:
        raise missing()
    if link.state in ("checking", "syncing"):
        raise Problem(409, "mirror_busy", "Let the worker finish or run recovery before retrying.")
    if (
        link.version != number
        or action == "approve"
        and (not link.review or refs.digest(link.review) != data["digest"])
    ):
        raise changed()
    if action in STATES and link.state not in STATES[action]:
        raise unavailable()
    if action not in ("remove", "pause"):
        if not connections.authorized(link):
            raise changed()
        if action == "reconnect":
            if bool(link.remote) != bool(data["revision"]):
                raise rotated()
            retired.append(link.credential)
            connect(link, data, created)
        elif not connections.resolve(link):
            raise rotated()
    if action == "approve":
        if data["confirm"] != ("exact" if link.policy == "exact" else "sync"):
            raise invalid()
        link.approval = data["digest"]
    elif action != "sync":
        link.approval = ""
    if action == "remove":
        retired.append(link.credential)
        link.credential = ""
    link.first_sync = action == "approve"
    link.review = None
    link.next_at = None
    link.state = {
        "approve": "sync_queued",
        "sync": "sync_queued",
        "reconnect": "preview_queued",
        "preview": "preview_queued",
        "pause": "paused",
        "remove": "removed",
    }[action]
    link.version += 1
    link.save()
    membership.log(repo, repo.owner, action.capitalize() + " mirror", str(link.pk))
    return {"ok": True}


def write(request, repo, **params):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    keys = CONTROLS[params["action"]] if params else CREATE
    data = fields(request, "request_id", *keys)
    key = data.pop("request_id")
    try:
        if str(UUID(key)) != key:
            raise invalid()
    except ValueError:
        raise invalid() from None
    payload = dict(data, request_id=key)
    for field in ("username", "token"):
        if field in payload:
            payload[field] = connections.binding(b"gp-mirror-receipt-v1.", [field, payload[field]])
    receipt, _ = collaboration.make_submission(request, payload)
    created, retired = [], []
    try:
        with transaction.atomic():
            current = access.reauthorize(request.principal, repo, "can_administer")
            response = collaboration.record(
                receipt, control if params else create, current, data, created, retired, **params
            )
            access.reauthorize(request.principal, current, "can_administer")
    except BaseException:
        for name in created:
            connections.forget(name)
        raise
    for name in retired:
        connections.forget(name)
    return response


def item(link, targets):
    return dict(
        id=link.pk,
        version=link.version,
        direction=link.direction,
        remote=link.remote,
        url=link.url,
        branches=link.branches,
        tags=link.tags,
        policy=link.policy,
        interval=link.interval,
        on_push=link.on_push,
        available=connections.resolve(link, targets) is not None,
        state=link.state,
        result=link.result,
        checked_at=link.checked_at,
        next_at=link.next_at,
        digest=refs.digest(link.review) if link.review else None,
        total=link.total,
        changes=link.changes,
    )


@endpoint("GET", "POST", manual_repo=True, anonymous=True)
def collection(request, pk):
    actor = request.principal
    if not actor.user and not access.public_repositories(actor).filter(pk=pk).exists():
        raise Problem(404, "repository_not_found", "Repository not found.")
    repo = access.authorized(actor, pk=pk, capability="can_administer")
    if request.method == "POST":
        return write(request, repo)
    fields(request)
    with read_snapshot():
        current = access.reauthorize(request.principal, repo, "can_administer")
        state, targets = connections.configuration()
        remotes = [
            target.public
            for name, target in sorted(targets.items())
            if target.repo_id == current.pk
            and (current.mode_record.mode != "hybrid" or target.direction == "push")
        ]
        rows = current.mirror_set.exclude(state="removed").order_by("pk")
        result = dict(
            **identity(current),
            configuration=state,
            custom=connections.enabled(),
            remotes=remotes,
            items=[item(link, targets) for link in rows],
        )
    access.reauthorize(request.principal, current, "can_administer")
    return result


@endpoint("POST", admin=True)
def actions(request, repo, mirror_id, action):
    return write(request, repo, mirror_id=mirror_id, action=action)
