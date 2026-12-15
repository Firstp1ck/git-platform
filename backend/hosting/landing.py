import re

from django.db import transaction

from . import merges, proposal_store
from . import review_rules as rules
from .actions import events as actions_events
from .access import authorized, forbidden, permissions, reauthorize
from .api import endpoint, fields, newest, read_snapshot
from .collaboration import cursor, positive, replay, submission, validate_body
from .errors import Problem, Unavailable, invalid, missing
from .models import MergeAttempt
from .participation import visibility_changed
from .publication import OID, locked
from .reviews import get_pull

PIN = ("generation", "base_oid", "head_oid")
INPUTS = {
    "merge-policy": ("branch", "version", "protected", "approvals", "checks", "queue_only"),
    "decisions": (*PIN, "decision", "body"),
    "checks": (*PIN, "name", "status"),
    "state": ("generation", "state"),
    "merge": (*PIN, "method"),
    "queue": (*PIN, "method"),
    "cancel": (),
}


def attempts(repo):
    return MergeAttempt.objects.filter(pull__repo=repo).select_related("actor", "pull")


def attempt_data(row):
    return {
        "id": row.pk,
        "number": row.pull.number,
        "actor": row.actor.username,
        "generation": row.generation,
        "base_oid": row.base_oid,
        "head_oid": row.head_oid,
        "method": row.method,
        "queued": row.queued,
        "status": row.status,
        "reason": row.reason,
        "created_at": row.created_at,
    }


def find_attempt(repo, attempt_id):
    row = attempts(repo).filter(pk=attempt_id).first()
    if not row:
        raise missing()
    return row


@endpoint("GET", atomic_read=True)
def history(request, repo, number=None):
    before = cursor(request)
    if number is None:
        return newest(attempts(repo), before, attempt_data)
    pull = get_pull(repo, number)
    rows = pull.decision_set
    return newest(rows.select_related("actor"), before, rules.history)


def read_access(actor, repo, capability=None):
    if actor.user is not None:
        actor.revalidate()
    return authorized(actor, pk=repo.pk, capability=capability)


def summary(actor, repo, pull, revision, empty, attempt, result):
    rights = permissions(actor, repo)
    rule = rules.policy(repo, pull.base)
    votes, checks = rules.effective(repo, pull, revision)
    return {
        "state": pull.lifecycle.state,
        "generation": pull.lifecycle.generation,
        "revision": revision,
        "policy": rules.policy_data(rule),
        "decisions": [rules.history(row, summary=True) for row in votes],
        "checks": [rules.history(row) for row in checks],
        "blockers": list(rules.blockers(repo, pull, revision, empty, rule, votes, checks, attempt)),
        "attempt": dict(attempt_data(attempt), result=result) if attempt else None,
        "can_decide": rights.can_push and pull.author_id != actor.user.pk,
        "can_manage": rights.can_push,
        "can_report": rights.can_administer,
    }


@endpoint("GET")
def review(request, repo, number=None, attempt_id=None):
    fields(request)
    actor = request.principal
    with locked(repo) as work:
        with read_snapshot():
            snapshot = read_access(actor, repo)
            if number:
                pull = get_pull(repo, number, lifecycle=True)
                attempt = attempts(repo).filter(pull=pull).last()
            else:
                attempt = find_attempt(repo, attempt_id)
        failure = None
        try:
            if number:
                revision = work.comparison(pull)
                empty = revision is not None and work.empty(revision)
            result = work.evidence(attempt)
        except Problem as error:
            failure = error
        with read_snapshot():
            current = read_access(actor, repo)
            if current.visibility_version != snapshot.visibility_version:
                if number and pull.external or attempt and attempt.pull.external:
                    raise visibility_changed()
                raise Unavailable("Repository visibility check")
            if failure:
                raise failure
            if number:
                return summary(actor, current, pull, revision, empty, attempt, result)
            return dict(attempt_data(attempt), result=result)


@endpoint("GET", "POST", admin=True)
def policy(request, repo):
    if request.method == "POST":
        return write(request, repo, "merge-policy")
    branch = fields(request, "branch")["branch"] if "branch" in request.GET else None
    if branch is None:
        fields(request)
    else:
        with locked(repo) as work:
            work.validate_branch(branch)
    with read_snapshot():
        current = read_access(request.principal, repo, "can_administer")
        if branch is not None:
            return rules.policy_data(rules.policy(current, branch))
        rows = current.mergepolicy_set.filter(protected=True).order_by("branch")
        return {"items": [rules.policy_data(row) for row in rows]}


@endpoint("GET", "POST", post="can_administer", atomic_read=True)
def checks(request, repo, number):
    if request.method == "POST":
        return write(request, repo, "checks", number)
    return newest(
        get_pull(repo, number).checkreport_set.select_related("actor"),
        cursor(request),
        rules.history,
    )


def check_state(pull, data):
    source = "closed" if data.get("state") == "open" else "open"
    if pull.lifecycle.state != source or pull.lifecycle.generation != data["generation"]:
        raise Problem(409, "state_changed", "Refresh the pull request.")


def change_state(pull, state):
    lifecycle = pull.lifecycle
    if state == "closed":
        waiting = pull.mergeattempt_set.filter(status="waiting").first()
        if waiting:
            merges.cancel(waiting)
    else:
        lifecycle.generation += 1
    lifecycle.state = state
    lifecycle.save()


def validate(action, data):
    if "generation" in data:
        data["generation"] = positive(data["generation"])
    for field in ("base_oid", "head_oid"):
        if field in data and not re.fullmatch(OID, data[field]):
            raise invalid("Expected full commit IDs.")
    if action == "merge-policy":
        rules.parse_policy(data)
    elif action == "decisions":
        if data["decision"] not in ("approve", "request_changes", "withdraw"):
            raise invalid()
        validate_body(data["body"], required=data["decision"] == "request_changes")
    elif action == "checks":
        if not re.fullmatch(rules.CHECK_NAME, data["name"]) or data["status"] not in (
            "pending",
            "success",
            "failure",
            "cancelled",
        ):
            raise invalid()
    elif action == "state" and data["state"] not in ("open", "closed"):
        raise invalid()
    elif action in ("merge", "queue") and data["method"] not in ("merge", "squash"):
        raise invalid()


def comparison(work, pull, data):
    revision = work.comparison(pull)
    if not revision:
        raise Problem(409, "comparison_unavailable", "A branch or common ancestor is missing.")
    if any(revision[key] != data[key] for key in ("base_oid", "head_oid")):
        raise Problem(409, "revision_changed", "The branches changed. Refresh the comparison.")
    return revision


def write(request, repo, action, number=None, attempt_id=None):
    actor = request.principal
    capability = "can_administer" if action in ("merge-policy", "checks") else "can_push"
    receipt, data = submission(request, *INPUTS[action])
    with locked(repo) as work:
        with transaction.atomic():
            current = reauthorize(actor, repo, capability)
            pull = get_pull(current, number) if number else None
            if action == "decisions" and pull.author_id == actor.user.pk:
                raise forbidden()
            saved = replay(receipt)
            if not saved and pull and pull.external:
                proposal_store.current(pull)
            snapshot = current
        if saved:
            merges.reconcile(work)
            with transaction.atomic():
                reauthorize(actor, repo, capability)
            return saved
        merges.ensure_resolved(work)
        validate(action, data)
        failure = None
        try:
            if pull:
                check_state(pull, data)
            if action == "merge-policy":
                work.validate_branch(data["branch"])
                exists = (
                    not data["protected"] or work.ref("refs/heads/" + data["branch"]) is not None
                )
            if "base_oid" in data:
                revision = comparison(work, pull, data)
                if action in ("merge", "queue"):
                    empty = work.empty(revision)
        except Problem as error:
            failure = error
        with transaction.atomic():
            current = reauthorize(actor, repo, capability)
            if saved := replay(receipt):
                return saved
            if pull and pull.external and current.visibility_version != snapshot.visibility_version:
                raise visibility_changed()
            if failure:
                raise failure
            if pull:
                check_state(pull, data)
            receipt.response = {"ok": True}
            if action == "merge-policy":
                rules.edit_policy(current, actor.user, data, exists)
            elif action == "state":
                change_state(pull, data["state"])
                ev_act = "closed" if data["state"] == "closed" else "reopened"
                actions_events.capture_sql_event(
                    current,
                    "pull_request",
                    ev_act,
                    f"pull:{pull.pk}:{ev_act}:{receipt.request_id}",
                    actor=actor.user,
                    ref=f"refs/heads/{pull.base}",
                    pull_number=pull.number,
                    pull_generation=pull.lifecycle.generation,
                    payload={"number": pull.number, "state": data["state"], "merged": False},
                )
            elif action == "cancel":
                merges.cancel(find_attempt(current, attempt_id))
            elif action == "decisions":
                rules.decide(pull, actor.user, revision, data["decision"], data["body"])
                actions_events.capture_sql_event(
                    current,
                    "pull_request_review",
                    "submitted",
                    f"pull_review:{pull.pk}:{receipt.request_id}",
                    actor=actor.user,
                    ref=f"refs/heads/{pull.base}",
                    pull_number=pull.number,
                    pull_generation=pull.lifecycle.generation,
                    base_oid=revision["base_oid"],
                    head_oid=revision["head_oid"],
                    payload={"number": pull.number, "decision": data["decision"]},
                )
            elif action == "checks":
                rules.report(pull, actor.user, revision, data["name"], data["status"])
            else:
                attempt = merges.accept(
                    current, pull, actor, revision, empty, data["method"], action == "queue"
                )
                receipt.response = {"id": attempt.pk}
            receipt.save(force_insert=True)
        if action == "merge":
            merges.dispatch(work, attempt)
        return receipt.response


@endpoint("POST", post="can_push")
def command(request, repo, action, number=None, attempt_id=None):
    return write(request, repo, action, number, attempt_id)
