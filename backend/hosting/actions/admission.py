"""Exclusive owner of ActionRun and ActionAttempt admission records.

M1 records durable admissions (including rejected pre-job validation failures
and pending admissions bound to owner policy and requesting credentials) while
keeping execution disabled until M2.
"""

from django.db.models import Max

from .. import merges
from ..access import authorized, forbidden
from ..errors import Problem, invalid
from ..models import ActionAttempt, ActionPolicy, ActionRun
from . import invalidation, manifest

invalidate_pending = invalidation.invalidate_pending


def _next_run_number(repo):
    last = ActionRun.objects.filter(repo=repo).aggregate(n=Max("number"))["n"]
    return (last or 0) + 1


def _next_admission_id(repo):
    last = ActionAttempt.objects.filter(repo=repo).aggregate(n=Max("admission_id"))["n"]
    return (last or 0) + 1


def _next_attempt_number(run):
    last = ActionAttempt.objects.filter(run=run).aggregate(n=Max("attempt_number"))["n"]
    return (last or 0) + 1


def admit(
    repo,
    actor,
    *,
    event_key,
    event_name,
    path,
    source_commit,
    validated,
    trigger_kind="manual",
    inputs=None,
):
    """Record an ActionRun (or append a rerun ActionAttempt) inside an IMMEDIATE transaction.

    Persists failed admissions (validation errors, unapproved policy, changed
    dependency fingerprint, unapproved trigger) with exact status and diagnostics
    so required work blocks from the first evaluation. Approved valid admissions
    persist with `status="pending"` and `reason="execution_disabled_m1"`.
    """
    from . import definitions

    if trigger_kind not in ("automatic", "manual"):
        raise invalid("Unsupported Actions trigger kind.")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise invalid("Expected an object of normalized inputs.")

    cred = {}
    if trigger_kind == "manual":
        authorized(actor, pk=repo.pk, capability="can_push")
        cred = merges.credential(actor)
        actor_user = actor.user
    else:
        if not repo.owner.is_active:
            raise forbidden()
        actor_user = repo.owner

    owner = repo.owner
    defn = None
    active_policy = None
    status = "rejected"
    reason = "validation_invalid"
    graph_digest = ""

    if validated["status"] != "valid":
        status = "rejected"
        reason = f"validation_{validated['status']}"
    else:
        defn = definitions.record_definition(repo, validated)
        graph_digest = validated["graph_sha256"]
        latest_policy = definitions.latest_for_path(repo, path)
        if latest_policy is None or not latest_policy.enabled:
            reason = "policy_not_approved"
        elif latest_policy.approval_fingerprint != validated["approval_fingerprint"]:
            reason = "approval_fingerprint_mismatch"
        elif event_name not in latest_policy.triggers:
            reason = "trigger_not_approved"
        elif not owner.is_active:
            reason = "owner_inactive"
        else:
            active_policy = latest_policy
            status = "pending"
            reason = "execution_disabled_m1"

    run = ActionRun.objects.filter(repo=repo, event_key=event_key, path=path).first()
    if run is None:
        run = ActionRun.objects.create(
            repo=repo,
            number=_next_run_number(repo),
            event_key=event_key,
            event_name=event_name,
            path=path,
            source_commit=source_commit,
            definition=defn,
            policy=active_policy,
        )

    attempt = ActionAttempt.objects.create(
        run=run,
        repo=repo,
        attempt_number=_next_attempt_number(run),
        admission_id=_next_admission_id(repo),
        actor=actor_user,
        original_owner=owner,
        trigger_kind=trigger_kind,
        policy=active_policy,
        policy_version=active_policy.version if active_policy is not None else None,
        engine_revision=validated.get("engine_revision") or manifest.ENGINE_REVISION,
        inputs=inputs,
        graph_digest=graph_digest,
        status=status,
        reason=reason,
        diagnostics=validated.get("diagnostics") or [],
        **cred,
    )
    return attempt


def revalidate_attempt(attempt):
    """Recheck owner, active policy, and manual credential for a pending attempt.

    Transitions the attempt to `invalidated` with a specific reason if any
    bound authority has been revoked, disabled, or superseded.
    """
    if attempt.status != "pending":
        return False

    repo = attempt.repo
    if repo.owner_id != attempt.original_owner_id or not repo.owner.is_active:
        attempt.status = "invalidated"
        attempt.reason = "owner_changed"
        attempt.save(update_fields=["status", "reason"])
        return False

    latest_policy = (
        ActionPolicy.objects.filter(repo=repo, path=attempt.run.path)
        .order_by("-version")
        .first()
    )
    if latest_policy is None or not latest_policy.enabled:
        attempt.status = "invalidated"
        attempt.reason = "policy_disabled"
        attempt.save(update_fields=["status", "reason"])
        return False
    if (
        attempt.policy_id is None
        or latest_policy.approval_fingerprint != attempt.policy.approval_fingerprint
    ):
        attempt.status = "invalidated"
        attempt.reason = "policy_changed"
        attempt.save(update_fields=["status", "reason"])
        return False

    if attempt.trigger_kind == "manual":
        try:
            original = merges.original_actor(attempt)
            original.revalidate()
            authorized(original, pk=repo.pk, capability="can_push")
        except Problem as error:
            attempt.status = "invalidated"
            attempt.reason = (
                "grant_changed" if error.status == 403 else "credential_revoked"
            )
            attempt.save(update_fields=["status", "reason"])
            return False

    return True
