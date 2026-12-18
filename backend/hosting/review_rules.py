"""Review requirements shared by summaries, acceptance and final admission."""

import re

from django.db.models import Max, Q

from . import workflows
from .actions import requirements as actions_requirements
from .access import digest
from .errors import Limit, Problem, invalid
from .membership import log
from .models import ACTIVE, CheckReport, Decision, Grant, MergeAttempt, MergePolicy, TeamMember

CHECK_NAME = r"[a-z0-9][a-z0-9_-]{0,31}"


def policy(repo, branch):
    return MergePolicy.objects.filter(repo=repo, branch=branch).first() or MergePolicy(
        repo=repo, branch=branch
    )


def policy_data(rule):
    return {
        key: getattr(rule, key)
        for key in ("branch", "version", "protected", "approvals", "checks", "queue_only")
    }


def edit_policy(repo, user, data, exists):
    rule = policy(repo, data["branch"])
    if rule.version != data["version"]:
        raise Problem(409, "policy_changed", "The branch rule changed. Refresh the rule.")
    if not data["protected"] and (workflows.required(rule) or actions_requirements.required(rule)):
        raise Problem(
            409,
            "requirements_present",
            "Remove required workflows and Actions jobs before removing branch protection.",
        )
    if not data["queue_only"] and actions_requirements.queue_required(rule):
        raise Problem(
            409,
            "requirements_present",
            "Turn off queue checks for the Actions jobs before allowing immediate merges.",
        )
    if not exists:
        raise Problem(404, "ref_not_found", "Branch not found.")
    if policy_data(rule) == data:
        return
    if (
        data["protected"]
        and not rule.protected
        and repo.mergepolicy_set.filter(protected=True).count() >= 32
    ):
        raise Limit()
    for key, value in data.items():
        setattr(rule, key, value)
    rule.version += 1
    rule.save()
    subject = f"{rule.branch} (v{rule.version})"
    if len(subject) > 200:
        subject = f"sha256:{digest(rule.branch)} (v{rule.version})"
    log(repo, user, "Change merge policy", subject)


def parse_policy(data):
    def number(value):
        if not re.fullmatch(r"0|[1-9][0-9]{0,17}", value):
            raise invalid()
        return int(value)

    for field in ("protected", "queue_only"):
        if data[field] not in ("true", "false"):
            raise invalid()
        data[field] = data[field] == "true"
    data["version"] = number(data["version"])
    data["approvals"] = number(data["approvals"])
    names = data["checks"].split(",") if data["checks"] else []
    if (
        len(names) > 16
        or len(set(names)) != len(names)
        or any(not re.fullmatch(CHECK_NAME, name) for name in names)
        or data["approvals"] > 10
        or (not data["protected"] and (data["approvals"] or data["queue_only"] or names))
    ):
        raise invalid()
    data["checks"] = sorted(names)


def pinned(pull, revision):
    return dict(
        pull=pull,
        generation=pull.lifecycle.generation,
        base_oid=revision["base_oid"],
        head_oid=revision["head_oid"],
    )


def history(row, *, summary=False):
    result = {
        "id": row.pk,
        "actor": row.actor.username,
        "generation": row.generation,
        "base_oid": row.base_oid,
        "head_oid": row.head_oid,
        "created_at": row.created_at,
    }
    if isinstance(row, Decision):
        result["decision"] = row.decision
        if not summary:
            result["body"] = row.body
    else:
        result.update(producer=row.producer, name=row.name, status=row.status)
    return result


def distinct_limit(rows, key, value, limit):
    if not rows.filter(**{key: value}).exists() and rows.values(key).distinct().count() >= limit:
        raise Limit()


def decide(pull, user, revision, decision, body):
    pin = pinned(pull, revision)
    distinct_limit(Decision.objects.filter(**pin), "actor", user, 1000)
    Decision.objects.create(**pin, actor=user, decision=decision, body=body)


def report(pull, user, revision, name, status):
    pin = pinned(pull, revision)
    distinct_limit(CheckReport.objects.filter(**pin), "name", name, 100)
    CheckReport.objects.create(**pin, actor=user, name=name, status=status)


def latest(rows, key):
    ids = rows.values(key).annotate(latest_id=Max("id")).values("latest_id")
    return rows.filter(pk__in=ids).select_related("actor")


def effective(repo, pull, revision):
    if not revision:
        return [], []
    pin = pinned(pull, revision)
    direct = Grant.objects.filter(repo=repo, role="writer").values("user_id")
    team = TeamMember.objects.filter(team__repo=repo, team__role="writer").values("user_id")
    eligible = Q(actor_id=repo.owner_id) | Q(actor_id__in=direct) | Q(actor_id__in=team)
    votes = (
        latest(Decision.objects.filter(**pin), "actor_id")
        .filter(eligible, actor__is_active=True)
        .exclude(actor_id=pull.author_id)
        .exclude(decision="withdraw")
        .defer("body")
        .order_by("actor__username")
    )
    checks = latest(CheckReport.objects.filter(**pin), "name").order_by("name")
    return list(votes), list(checks)


def requirements(rule, pull, revision, votes, checks):
    if any(v.decision == "request_changes" for v in votes):
        yield "changes_requested"
    if sum(v.decision == "approve" for v in votes) < rule.approvals:
        yield "approvals_missing"
    if (
        set(rule.checks) - {r.name for r in checks if r.status == "success"}
        or any(row["status"] != "success" for row in workflows.checks(rule, pull, revision))
        or not actions_requirements.satisfied(rule, pull, revision)
    ):
        yield "checks_required"


def immediate_blockers(repo, pull, rule, attempt=None):
    if rule.queue_only:
        yield "queue_only"
    others = MergeAttempt.objects.filter(
        pull__repo=repo, target_ref="refs/heads/" + pull.base, status="waiting", queued=True
    ).exclude(pull=pull)
    if attempt and attempt.status == "waiting":
        others = others.filter(pk__lt=attempt.pk)
    if others.exists():
        yield "queue_waiting"


def blockers(repo, pull, revision, empty, rule, votes, checks, attempt):
    if MergeAttempt.objects.filter(pull__repo=repo, status="recovery_required").exists():
        yield "recovery_required"
    if pull.lifecycle.state != "open":
        yield pull.lifecycle.state
        return
    if not revision:
        yield "comparison_unavailable"
    elif empty:
        yield "empty_change"
    if attempt and attempt.status in ACTIVE:
        yield "active_attempt"
    yield from requirements(rule, pull, revision, votes, checks)
    yield from immediate_blockers(repo, pull, rule, attempt)
