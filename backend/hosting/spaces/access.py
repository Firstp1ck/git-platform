"""A project grant never substitutes for a seat in a private space."""

import re
from contextlib import contextmanager

from django.conf import settings
from django.db import transaction
from django.db.models import F, Max

from ..access import authorized, digest, forbidden, permissions, unrestricted
from ..api import positive, read_snapshot
from ..errors import LIST_LIMIT, Problem, Unavailable, bounded, missing
from ..models import GatewayUpdate, HybridWriter, Space, SpaceAudit, SpacePublisher
from ..publication import locked

ROLES = ("viewer", "reviewer", "contributor", "manager", "owner")
OPAQUE = r"[a-f0-9]{32}"


def check_enabled():
    if not settings.HYBRID_ENABLED:
        raise Problem(409, "hybrid_disabled", "Ask the operator to enable Hybrid storage.")


def identity(actor):
    return (
        "account:" + actor.token.digest if actor.token else "session:" + digest(actor.session_key)
    )


def project(actor, pk):
    unrestricted(actor)
    actor.revalidate()
    return authorized(actor, pk=pk)


def is_writer(repo, user):
    return user.is_active and (
        user.pk == repo.owner_id
        or repo.grant_set.filter(user=user, role="writer").exists()
        or repo.team_set.filter(teammember__user=user, role="writer").exists()
    )


def delegated(repo, user):
    return (
        is_writer(repo, user)
        and HybridWriter.objects.filter(repo=repo, user=user, delegated=True).exists()
    )


def owner(repo, user):
    if repo.owner_id != user.pk:
        raise forbidden()


def creator(repo, user):
    return repo.owner_id == user.pk or delegated(repo, user)


def writer(repo, user):
    return HybridWriter.objects.filter(repo=repo, user=user).first()


def mode_data(actor, repo):
    mode = repo.mode_record
    rights = permissions(actor, repo)
    hybrid = mode.mode == "hybrid"
    record = writer(repo, actor.user) if hybrid and rights.can_push else None
    return dict(
        mode=mode.mode,
        version=mode.version,
        enabled=settings.HYBRID_ENABLED,
        can_create=hybrid
        and not actor.scoped
        and (rights.can_administer or bool(record and record.delegated)),
        delegates=bounded(
            list(
                repo.hybridwriter_set.filter(delegated=True)
                .order_by("user__username")
                .values_list("user__username", flat=True)[: LIST_LIMIT + 1]
            )
        )
        if rights.can_administer
        else [],
        branches=mode.branches if rights.can_push else [],
        paths=mode.paths if rights.can_push else [],
        acknowledged=bool(record and record.acknowledged == mode.version),
    )


def seats(space):
    return (
        space.spaceseat_set.filter(user__is_active=True)
        .select_related("user", "membership__team")
        .order_by("user__username", "source")
    )


def role(space, user):
    if space.sealed or not user.is_active:
        return None
    if space.repo.owner_id == user.pk:
        return "owner"
    roles = set(seats(space).filter(user=user).values_list("role", flat=True))
    if "manager" in roles and not delegated(space.repo, user):
        roles.remove("manager")
    return max(roles, key=ROLES.index, default=None)


def require(space, user, minimum="viewer"):
    access = role(space, user)
    if not access:
        raise missing()
    if ROLES.index(access) < ROLES.index(minimum):
        raise forbidden()
    return access


def lookup(repo, name, *, sealed=False):
    if repo.mode_record.mode != "hybrid" or not re.fullmatch(OPAQUE, name):
        raise missing()
    item = repo.space_set.filter(pk=name, sealed=sealed).first()
    if not item:
        raise missing()
    return item


def current(actor, repo, name, minimum="viewer"):
    space = lookup(project(actor, repo.pk), name)
    require(space, actor.user, minimum)
    return space


def can_publish(space, user, base):
    return user.is_active and (
        user.pk == space.repo.owner_id
        or (
            role(space, user) == "manager"
            and SpacePublisher.objects.filter(
                seat__space=space, seat__user=user, base=base
            ).exists()
        )
    )


def members(space):
    rows = [dict(user=space.repo.owner.username, role="owner", source="owner", team=None)]
    for seat in seats(space)[: LIST_LIMIT + 1]:
        rows.append(
            dict(
                user=seat.user.username,
                role=seat.role,
                source="team" if seat.membership_id else seat.source,
                team=seat.membership.team.name if seat.membership_id else None,
            )
        )
    return bounded(rows)


def rules(space):
    return bounded(
        [
            dict(
                id=row.number,
                branch=row.branch,
                base=row.base,
                paths=row.paths,
                pushers=row.pushers,
                additions=row.additions,
                deletions=row.deletions,
                active=row.active,
                publisher=row.publisher.username,
            )
            for row in space.spacerule_set.select_related("publisher").order_by("-number")[
                : LIST_LIMIT + 1
            ]
        ]
    )


def publishers(space):
    return bounded(
        [
            dict(user=user, base=base)
            for user, base in SpacePublisher.objects.filter(seat__space=space)
            .order_by("seat__user__username", "base")
            .values_list("seat__user__username", "base")[: LIST_LIMIT + 1]
        ]
    )


def audit(space, actor, action, detail):
    SpaceAudit.objects.create(space=space, actor=actor, action=action, detail=detail)


def bump(space):
    Space.objects.filter(pk=space.pk).update(version=F("version") + 1)


def number(rows):
    return 1 + (rows.aggregate(last=Max("number"))["last"] or 0)


def check_version(space, version):
    if positive(version) != space.version:
        raise Problem(409, "space_changed", "Review the current audience and publication rules.")


def settled(space):
    if GatewayUpdate.objects.filter(space=space, state="receiving").exists():
        raise Unavailable("Pending private receive")


@contextmanager
def write(actor, repo, name, minimum):
    with read_snapshot():
        space = current(actor, repo, name, minimum)
    with locked(space), transaction.atomic():
        space = current(actor, repo, name, minimum)
        settled(space)
        yield space


def receipt(attempt, result):
    attempt.response = result
    attempt.save(force_insert=True)
    return result


def suspend(repo, actor):
    for space in repo.space_set.filter(sealed=False):
        space.spacetoken_set.filter(revoked=False).update(revoked=True)
        space.spacerule_set.filter(active=True).update(active=False)
        space.spaceseat_set.all().delete()
        space.sealed = True
        space.version = F("version") + 1
        space.save(update_fields=["sealed", "version"])
        audit(space, actor, "Seal", "All access, credentials and rules suspended.")
    repo.hybridwriter_set.all().delete()
