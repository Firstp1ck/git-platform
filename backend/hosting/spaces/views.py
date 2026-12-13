import secrets
from uuid import UUID

from .. import browse, credentials
from ..access import digest, forbidden, unrestricted
from ..api import endpoint, fields, read_snapshot
from ..collaboration import replay, submission
from ..errors import LIST_LIMIT, Limit, bounded, invalid, missing
from . import access


@endpoint("GET", atomic_read=True)
def mode(request, repo):
    fields(request)
    return access.mode_data(request.principal, repo)


def summary(space, role):
    return dict(id=space.pk, name=space.name, version=space.version, role=role, sealed=space.sealed)


@endpoint("GET", atomic_read=True)
def collection(request, repo):
    fields(request)
    unrestricted(request.principal)
    if repo.mode_record.mode != "hybrid":
        return {"items": []}
    rows = repo.space_set.all()
    if request.user.pk != repo.owner_id:
        rows = rows.filter(sealed=False, spaceseat__user=request.user).distinct()
    return {
        "items": bounded(
            [
                summary(row, "owner" if row.sealed else access.require(row, request.user))
                for row in rows.order_by("name", "id")[: LIST_LIMIT + 1]
            ]
        )
    }


def token_data(row):
    return dict(
        id=row.number, scope=row.scope, issuance_id=row.issuance.identifier, version=row.version
    )


@endpoint("GET", atomic_read=True)
def detail(request, repo, name):
    fields(request)
    unrestricted(request.principal)
    space = access.lookup(repo, name)
    role = access.require(space, request.user)
    tokens = (
        space.spacetoken_set.filter(user=request.user, revoked=False)
        .select_related("issuance")
        .order_by("-number")
    )
    return dict(
        **summary(space, role),
        members=access.members(space),
        rules=access.rules(space),
        publishers=access.publishers(space) if role in ("manager", "owner") else [],
        tokens=bounded([token_data(t) for t in tokens[: LIST_LIMIT + 1]]),
        clone_url=request.build_absolute_uri(f"/git/spaces/{repo.pk}/{name}.git"),
    )


@endpoint("POST", post=None)
def issue(request, repo, name):
    actor = request.principal
    if actor.token:
        raise forbidden()
    data = fields(request, "password", "issuance_id", "scope", "version")
    scope = data["scope"]
    if request.META.get("QUERY_STRING") or scope not in ("read", "write"):
        raise invalid()
    try:
        key = UUID(data["issuance_id"])
    except ValueError:
        raise invalid() from None
    minimum = "contributor" if scope == "write" else "viewer"
    access.current(actor, repo, name, minimum)
    credentials.confirm(actor, data["password"])
    with access.write(actor, repo, name, minimum) as space:
        issuance = credentials.reserve_issuance(actor.user, key)
        access.check_version(space, data["version"])
        rows = space.spacetoken_set
        if rows.filter(user=actor.user, revoked=False).count() >= LIST_LIMIT:
            raise Limit()
        secret = "spc_" + secrets.token_urlsafe(32)
        token = rows.create(
            number=access.number(rows),
            user=actor.user,
            scope=scope,
            issuance=issuance,
            digest=digest(secret),
            version=space.version,
        )
        access.audit(space, actor.user, "Issue", f"Issued {scope} credential {token.number}.")
        return dict(**token_data(token), token=secret)


@endpoint("POST", post=None)
def revoke(request, repo, name, token_id):
    attempt, data = submission(request, "version")
    with access.write(request.principal, repo, name, "viewer") as space:
        if saved := replay(attempt):
            return saved
        access.check_version(space, data["version"])
        if not space.spacetoken_set.filter(
            user=request.user, number=token_id, revoked=False
        ).update(revoked=True):
            raise missing()
        access.audit(space, request.user, "Revoke", f"Revoked credential {token_id}.")
        return access.receipt(attempt, {"ok": True})


@endpoint("GET")
def code(request, repo, name, view):
    actor = request.principal
    with read_snapshot():
        space = access.current(actor, repo, name)
    if view == "branches":
        fields(request)
        result = {"items": browse.branches(space) if space.provisioned else []}
    else:
        data = fields(request, "ref", "path")
        if not space.provisioned:
            raise missing()
        result = browse.browse(space, **data, view=view)
    with read_snapshot():
        access.current(actor, repo, name)
    return result


@endpoint("GET", atomic_read=True)
def activity(request, repo, name, view):
    fields(request)
    unrestricted(request.principal)
    space = access.lookup(repo, name)
    access.require(space, request.user, "manager" if view == "audit" else "viewer")
    if view == "audit":
        rows = space.spaceaudit_set.select_related("actor").order_by("-pk")[:50]
        return {
            "items": [
                dict(
                    actor=row.actor.username if row.actor else None,
                    action=row.action,
                    detail=row.detail,
                    created_at=row.created_at,
                )
                for row in rows
            ]
        }
    access.settled(space)
    rows = (
        space.gatewayupdate_set.exclude(state="receiving")
        .select_related("rule__pull")
        .defer("pack", "public_pack")
        .order_by("-sequence")[:50]
    )
    return {
        "items": [
            dict(
                sequence=row.sequence,
                branch=row.branch,
                oid=row.oid,
                state=row.state,
                detail=row.detail,
                public_oid=row.public_oid,
                pull=row.rule.pull.number if row.state == "published" else None,
                created_at=row.created_at,
            )
            for row in rows
        ]
    }
