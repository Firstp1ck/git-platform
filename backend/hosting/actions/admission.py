"""Exclusive owner of ActionRun and ActionAttempt admission records.

M1 records durable admissions (including rejected pre-job validation failures
and pending admissions bound to owner policy, repository visibility/mode
generations, and requesting credentials) while keeping execution disabled until
M2.
"""

from django.db import transaction
from django.db.models import Max

from .. import merges
from ..access import Principal, authorized, forbidden
from ..errors import Problem, invalid
from ..models import ActionAttempt, ActionPolicy, ActionRun, Repository
from . import invalidation, manifest

invalidate_pending = invalidation.invalidate_pending


def _next_run_number(repo):
    last = ActionRun.objects.filter(repo=repo).aggregate(n=Max("number"))["n"]
    return (last or 0) + 1


def event_actor_can_push(user, repo):
    """Whether `user`, the actor of a run's original event, is active and may still push to `repo`."""
    if not user.is_active:
        return False
    try:
        authorized(Principal(user), pk=repo.pk, capability="can_push")
    except Problem:
        return False
    return True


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
    initial_status="pending",
    initial_reason=None,
    event_actor=None,
):
    """Record an ActionRun (or append a rerun ActionAttempt) inside an IMMEDIATE transaction.

    Persists failed admissions (validation errors, unapproved policy, changed
    dependency fingerprint, unapproved trigger) with exact status and diagnostics
    so required work blocks from the first evaluation. Approved valid admissions
    persist with `status="pending"` and `reason="execution_disabled_m1"`.

    `event_actor` is the user an automatic run acts for (`github.actor`) when that is not the
    owner; reruns then need that user to keep push access.
    """
    from . import definitions

    if trigger_kind not in ("automatic", "manual"):
        raise invalid("Unsupported Actions trigger kind.")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise invalid("Expected an object of normalized inputs.")

    repo = Repository.objects.select_related("owner", "mode_record").get(pk=repo.pk)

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
            status = initial_status if initial_status in ("pending", "waiting") else "pending"
            reason = initial_reason or ("queued_from_event" if status == "waiting" else "execution_disabled_m1")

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
        event_actor=event_actor,
        original_owner=owner,
        trigger_kind=trigger_kind,
        policy=active_policy,
        policy_version=active_policy.version if active_policy is not None else None,
        visibility_version=repo.visibility_version,
        mode_version=repo.mode_record.version,
        engine_revision=validated.get("engine_revision") or manifest.ENGINE_REVISION,
        inputs=inputs,
        graph_digest=graph_digest,
        status=status,
        reason=reason,
        diagnostics=validated.get("diagnostics") or [],
        **cred,
    )
    return attempt


def revalidate_attempt(
    attempt, *, allow_waiting=False, allow_active=False, allow_recovery=False, allow_finished=False
):
    """Recheck durable attempt status, owner, generations, policy identity, and manual credential.

    `allow_finished` also accepts an attempt that ended as succeeded or failed, for effects that
    follow a finished job (deployment requests); a cancelled, rejected or invalidated attempt
    never passes.

    Always reloads the attempt, repository, owner, and mode from the database
    inside a transaction so stale in-memory model instances cannot bypass
    deactivation, invalidation, visibility/mode transitions, or policy
    supersession.
    """
    allowed = {"pending"}
    if allow_waiting or allow_active:
        allowed.add("waiting")
    if allow_active:
        allowed.update(("leased", "running", "cleaning", "cancelling"))
    if allow_recovery:
        allowed.add("recovery_required")
    if allow_finished:
        allowed.update(("succeeded", "failed"))

    with transaction.atomic():
        current = (
            ActionAttempt.objects.select_related(
                "run", "repo", "repo__owner", "repo__mode_record", "policy"
            )
            .filter(pk=attempt.pk)
            .first()
        )
        if current is None:
            return False
        attempt.status = current.status
        attempt.reason = current.reason
        if current.status not in allowed:
            return False

        def _invalidate(reason):
            if current.status in ("pending", "waiting"):
                current.status = "invalidated"
                current.reason = reason
                current.save(update_fields=["status", "reason"])
                attempt.status = current.status
                attempt.reason = current.reason
            else:
                attempt.reason = reason
            return False

        repo = current.repo
        if not repo.ready:
            return _invalidate("repo_not_ready")
        if repo.owner_id != current.original_owner_id:
            return _invalidate("owner_changed")
        if not repo.owner.is_active:
            return _invalidate("owner_inactive")
        if repo.visibility_version != current.visibility_version:
            return _invalidate("visibility_changed")
        if repo.mode_record.version != current.mode_version:
            return _invalidate("mode_changed")

        latest_policy = (
            ActionPolicy.objects.filter(repo=repo, path=current.run.path)
            .order_by("-version")
            .first()
        )
        if latest_policy is None or not latest_policy.enabled:
            return _invalidate("policy_disabled")
        if (
            current.policy_id is None
            or latest_policy.pk != current.policy_id
            or latest_policy.version != current.policy_version
        ):
            return _invalidate("policy_superseded")
        if latest_policy.approval_fingerprint != current.policy.approval_fingerprint:
            return _invalidate("policy_changed")

        if current.trigger_kind == "manual":
            try:
                original = merges.original_actor(current)
                original.revalidate()
                authorized(original, pk=repo.pk, capability="can_push")
            except Problem as error:
                return _invalidate(
                    "grant_changed" if error.status == 403 else "credential_revoked"
                )
            # A rerun runs as the original event's actor (`github.actor`), so that user must
            # still be able to push, not only the user who asked for the rerun.
            if current.event_actor_id is not None and current.event_actor_id != current.actor_id:
                if not event_actor_can_push(current.event_actor, repo):
                    return _invalidate("grant_changed")

        return True
