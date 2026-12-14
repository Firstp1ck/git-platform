import re

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Prefetch

from . import languages
from .actions import invalidation as actions_admission
from .access import SLUG
from .api import endpoint, fields, newest
from .collaboration import cursor, record, submission
from .errors import LIST_LIMIT, Limit, Problem, invalid, missing
from .models import AccessRequest, Audit, Grant, Repository, Team, TeamMember


def slug(value):
    if not re.fullmatch(SLUG, value):
        raise invalid("Expected a lowercase slug of 1–64 characters.")
    return value


def account(username, *, removing=False):
    users = User.objects.all() if removing else User.objects.filter(is_active=True)
    try:
        return users.get(username=slug(username))
    except User.DoesNotExist:
        raise missing() from None


def log(repo, actor, action, subject):
    Audit.objects.create(repo=repo, actor=actor, action=action, subject=subject)


def ensure_space(rows):
    if rows.count() >= LIST_LIMIT:
        raise Limit()


def check_member(repo, member):
    if member.pk == repo.owner_id:
        raise invalid("The owner's access is permanent.")


def set_role(rows, role, **target):
    if role not in (*Grant.Role.values, "none"):
        raise invalid()
    current = rows.filter(**target).first()
    if role == "none":
        if not current:
            return False
        current.delete()
    elif not current:
        ensure_space(rows)
        rows.create(role=role, **target)
    elif current.role != role:
        current.role = role
        current.save(update_fields=["role"])
    else:
        return False
    return True


def grant(repo, actor, user, role):
    member = account(user, removing=role == "none")
    check_member(repo, member)
    if set_role(repo.grant_set, role, user=member):
        actions_admission.invalidate_pending(repo, reason="grant_changed")
        log(repo, actor, "Revoke grant" if role == "none" else f"Grant {role}", user)
    return {"ok": True}


def publish(repo, actor, visibility, confirm):
    if (
        visibility not in Repository.Visibility.values
        or confirm != f"{repo.owner.username}/{repo.name}"
    ):
        raise invalid("Confirm the repository by its exact owner/name.")
    if visibility != repo.visibility:
        repo.visibility = visibility
        repo.save(update_fields=["visibility"])
        actions_admission.invalidate_pending(repo, reason="visibility_changed")
        log(repo, actor, f"Make {visibility}", confirm)
        transaction.on_commit(lambda: languages.refresh(repo))
    return {"ok": True}


def set_team(repo, actor, name, role):
    if set_role(repo.team_set, role, name=slug(name)):
        actions_admission.invalidate_pending(repo, reason="grant_changed")
        log(repo, actor, "Remove team" if role == "none" else f"Set team {role}", name)
    return {"ok": True}


def team_member(repo, actor, name, user, action):
    if action not in ("add", "remove"):
        raise invalid()
    member = account(user, removing=action == "remove")
    check_member(repo, member)
    try:
        team = repo.team_set.get(name=slug(name))
    except Team.DoesNotExist:
        raise missing() from None
    membership = team.teammember_set.filter(user=member)
    if action == "add" and not membership.exists():
        ensure_space(TeamMember.objects.filter(team__repo=repo))
        team.teammember_set.create(user=member)
        actions_admission.invalidate_pending(repo, reason="grant_changed")
        log(repo, actor, "Add team member", f"{name} / {user}")
    elif action == "remove" and membership.delete()[0]:
        actions_admission.invalidate_pending(repo, reason="grant_changed")
        log(repo, actor, "Remove team member", f"{name} / {user}")
    return {"ok": True}


def request_access(repo, actor):
    if not repo.accessrequest_set.filter(user=actor).exists():
        ensure_space(repo.accessrequest_set)
        repo.accessrequest_set.create(user=actor)
        log(repo, actor, "Request access", actor.username)
    return {"ok": True}


def decide(repo, actor, user, decision):
    if decision not in ("approve", "deny"):
        raise invalid()
    member = account(user, removing=decision == "deny")
    try:
        pending = repo.accessrequest_set.get(user=member)
    except AccessRequest.DoesNotExist:
        raise missing() from None
    if decision == "approve" and not repo.grant_set.filter(user=member).exists():
        grant(repo, actor, user, Grant.Role.READER)
    pending.delete()
    log(repo, actor, "Approve request" if decision == "approve" else "Deny request", user)
    return {"ok": True}


@endpoint("GET", admin=True)
def audit(request, repo):
    return newest(
        repo.audit_set.select_related("actor"),
        cursor(request),
        lambda event: {
            "id": event.pk,
            "actor": event.actor.username if event.actor else None,
            "action": event.action,
            "subject": event.subject,
            "created_at": event.created_at,
        },
    )


def access_data(request, repo):
    grants = repo.grant_set.select_related("user").order_by("user__username")
    if "after" in request.GET:
        grants = grants.filter(user__username__gt=slug(fields(request, "after")["after"]))
    else:
        fields(request)
    members = list(grants[: LIST_LIMIT + 1])
    users = TeamMember.objects.select_related("user").order_by("user__username")
    teams = repo.team_set.order_by("name").prefetch_related(
        Prefetch("teammember_set", queryset=users)
    )
    pending = repo.accessrequest_set.select_related("user").order_by("user__username")
    return {
        "members": [{"user": m.user.username, "role": m.role} for m in members[:LIST_LIMIT]],
        "next": members[LIST_LIMIT - 1].user.username if len(members) > LIST_LIMIT else None,
        "teams": [
            {
                "name": team.name,
                "role": team.role,
                "members": [m.user.username for m in team.teammember_set.all()],
            }
            for team in teams
        ],
        "requests": [{"user": row.user.username, "created_at": row.created_at} for row in pending],
    }


@endpoint("GET", "POST", admin=True, atomic_post=True)
def access(request, repo):
    if request.method == "GET":
        return access_data(request, repo)
    attempt, data = submission(request, "user", "role")
    return record(attempt, grant, repo, request.user, **data)


@endpoint("POST", admin=True, atomic_post=True)
def visibility(request, repo):
    if repo.mode_record.mode == "hybrid":
        raise Problem(
            409, "mode_transition_required", "Review and seal spaces before changing mode."
        )
    attempt, data = submission(request, "visibility", "confirm")
    return record(attempt, publish, repo, request.user, **data)


@endpoint("POST", admin=True, atomic_post=True)
def teams(request, repo):
    attempt, data = submission(request, "name", "role")
    return record(attempt, set_team, repo, request.user, **data)


@endpoint("POST", admin=True, atomic_post=True)
def members(request, repo):
    attempt, data = submission(request, "name", "user", "action")
    return record(attempt, team_member, repo, request.user, **data)


@endpoint("POST", post="can_request_access", atomic_post=True)
def requests(request, repo):
    attempt, data = submission(request)
    return record(attempt, request_access, repo, request.user, **data)


@endpoint("POST", admin=True, atomic_post=True)
def decision(request, repo):
    attempt, data = submission(request, "user", "decision")
    return record(attempt, decide, repo, request.user, **data)
