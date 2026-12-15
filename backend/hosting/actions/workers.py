"""Exclusive owner of ActionPool, ActionSupervisor, JobAttempt leases, permits, and reconciliation.

Supervisors authenticate over a dedicated bearer token channel that has no
access to user sessions, cookies, Django keys, or repository management routes.
Reconciliation runs safely even when execution is disabled.
"""

import hmac
import re
import secrets
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from ..access import auth_required, digest, forbidden
from ..errors import Problem, invalid, missing
from ..models import (
    ActionAttempt,
    ActionJob,
    ActionLogChunk,
    ActionPool,
    ActionQuarantine,
    ActionSupervisor,
    JobAttempt,
)
from . import admission

LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 10
CAPACITY_WAIT_SECONDS = 1800
MAX_RECONCILE_OPS = 32
MAX_RECONCILE_SECONDS = 30.0
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}\Z")
IMAGE_DIGEST_RE = re.compile(r"^(?:sha256:)?[a-f0-9]{64}\Z")


def enroll_pool(
    *,
    name,
    labels,
    eligible_repos,
    image_digest,
    enabled=False,
    tenant="default",
    trust_class="standard",
    egress_policy="deny",
    max_concurrent_jobs=1,
    max_waiting_runs=32,
    vcpus=2,
    memory_mib=4096,
    pids_max=512,
    scratch_mib=16384,
    log_bytes_max=4 * 1024 * 1024,
    job_timeout_seconds=1800,
    run_timeout_seconds=7200,
    setup_timeout_seconds=120,
    cleanup_timeout_seconds=60,
):
    if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
        raise invalid("Pool name must be lowercase alphanumeric/hyphen/underscore.")
    if not isinstance(image_digest, str) or not IMAGE_DIGEST_RE.fullmatch(image_digest):
        raise invalid("image_digest must be a 64-hex SHA-256 digest.")
    if not isinstance(labels, list) or not labels or not all(isinstance(x, str) and x for x in labels):
        raise invalid("Pool labels must be a non-empty list of strings.")
    if not isinstance(eligible_repos, list):
        raise invalid("eligible_repos must be a list of repository IDs or ['*'].")
    pool, _ = ActionPool.objects.update_or_create(
        name=name,
        defaults={
            "enabled": bool(enabled),
            "tenant": tenant,
            "trust_class": trust_class,
            "labels": list(labels),
            "eligible_repos": list(eligible_repos),
            "image_digest": image_digest,
            "egress_policy": egress_policy,
            "max_concurrent_jobs": max_concurrent_jobs,
            "max_waiting_runs": max_waiting_runs,
            "vcpus": vcpus,
            "memory_mib": memory_mib,
            "swap_mib": 0,
            "pids_max": pids_max,
            "scratch_mib": scratch_mib,
            "log_bytes_max": log_bytes_max,
            "job_timeout_seconds": job_timeout_seconds,
            "run_timeout_seconds": run_timeout_seconds,
            "setup_timeout_seconds": setup_timeout_seconds,
            "cleanup_timeout_seconds": cleanup_timeout_seconds,
        },
    )
    return pool


def enroll_supervisor(pool, name):
    """Enroll a supervisor for `pool` and return `(supervisor, raw_token)` once."""
    if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
        raise invalid("Supervisor name must be lowercase alphanumeric/hyphen/underscore.")
    raw_token = secrets.token_urlsafe(32)
    supervisor = ActionSupervisor.objects.create(
        pool=pool,
        name=name,
        token_digest=digest(raw_token),
        enabled=True,
        protocol_version=pool.protocol_version,
    )
    return supervisor, raw_token


def revoke_supervisor(supervisor):
    supervisor.enabled = False
    supervisor.revoked_at = timezone.now()
    supervisor.save(update_fields=["enabled", "revoked_at"])
    return supervisor


def authenticate_supervisor(request):
    """Authenticate an enrolled supervisor token on the dedicated supervisor channel."""
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not header.startswith("Bearer "):
        raise auth_required()
    raw = header.removeprefix("Bearer ").strip()
    if len(raw) < 32 or len(raw) > 128:
        raise auth_required()
    hashed = digest(raw)
    sup = (
        ActionSupervisor.objects.select_related("pool")
        .filter(token_digest=hashed)
        .first()
    )
    if sup is None or not hmac.compare_digest(sup.token_digest, hashed):
        raise auth_required()
    if not sup.enabled or sup.revoked_at is not None:
        raise forbidden()
    return sup


def _check_enforcement(pool, enforcement):
    if not isinstance(enforcement, dict):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            "Supervisor must report verified host/guest enforcement limits before claiming work.",
        )
    if not enforcement.get("cgroup_v2"):
        raise Problem(400, "actions_enforcement_unverified", "cgroup v2 enforcement is required.")
    if not enforcement.get("swap_zero"):
        raise Problem(400, "actions_enforcement_unverified", "Zero swap enforcement is required.")
    if pool.egress_policy == "deny" and not enforcement.get("network_deny"):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            "Kernel-enforced network denial is required for this pool.",
        )
    pids_max = enforcement.get("pids_max")
    memory_mib = enforcement.get("memory_mib")
    if not isinstance(pids_max, int) or not (1 <= pids_max <= pool.pids_max):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            f"Enforced pids_max must be between 1 and {pool.pids_max}.",
        )
    if not isinstance(memory_mib, int) or not (1 <= memory_mib <= pool.memory_mib):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            f"Enforced memory_mib must be between 1 and {pool.memory_mib}.",
        )


def _is_quarantined(pool, machine_id, scope_id):
    return (
        ActionQuarantine.objects.filter(
            pool=pool, machine_id=machine_id, resolved_at__isnull=True
        ).exists()
        or ActionQuarantine.objects.filter(
            pool=pool, scope_id=scope_id, resolved_at__isnull=True
        ).exists()
    )


def quarantine_resource(pool, supervisor, claim, machine_id, scope_id, reason):
    return ActionQuarantine.objects.create(
        pool=pool,
        supervisor=supervisor,
        claim=claim,
        machine_id=machine_id,
        scope_id=scope_id,
        reason=reason[:128],
    )


def poll_and_claim(
    supervisor, *, machine_id, scope_id, image_digest, protocol_version, enforcement
):
    """Claim one eligible waiting ActionJob for an authenticated supervisor inside SQL."""
    if not isinstance(machine_id, str) or not ID_RE.fullmatch(machine_id):
        raise invalid("Invalid machine_id.")
    if not isinstance(scope_id, str) or not ID_RE.fullmatch(scope_id):
        raise invalid("Invalid scope_id.")
    if not isinstance(protocol_version, int) or protocol_version <= 0:
        raise invalid("Invalid protocol_version.")

    pool = supervisor.pool
    if not getattr(settings, "ACTIONS_ENABLED", False):
        return {"job": None, "reason": "execution_disabled"}
    if not pool.enabled:
        return {"job": None, "reason": "pool_disabled"}
    if protocol_version != pool.protocol_version or supervisor.protocol_version != pool.protocol_version:
        raise Problem(
            409,
            "actions_protocol_mismatch",
            "Supervisor protocol version does not match pool policy.",
        )
    if image_digest != pool.image_digest:
        raise Problem(
            409,
            "actions_image_mismatch",
            "Supervisor image digest does not match enrolled pool image_digest.",
        )

    _check_enforcement(pool, enforcement)

    with transaction.atomic():
        if _is_quarantined(pool, machine_id, scope_id):
            raise Problem(
                409,
                "actions_resource_quarantined",
                "Machine or scope identity is quarantined pending verified cleanup.",
            )

        active_in_pool = JobAttempt.objects.filter(
            pool=pool,
            status__in=("leased", "running", "cleaning", "cancelling", "recovery_required"),
        ).count()
        if active_in_pool >= pool.max_concurrent_jobs:
            return {"job": None, "reason": "pool_at_capacity"}

        now = timezone.now()
        wait_cutoff = now - timedelta(seconds=CAPACITY_WAIT_SECONDS)
        candidates = (
            ActionJob.objects.select_related("attempt", "repo")
            .filter(status="waiting", runner_label__in=(pool.labels or []))
            .order_by("id")[:16]
        )

        eligible_repos = pool.eligible_repos or []
        for job in candidates:
            if "*" not in eligible_repos and job.repo_id not in eligible_repos and str(job.repo_id) not in eligible_repos:
                continue
            if job.cancel_requested:
                job.status = "cancelled"
                job.conclusion = "cancelled"
                job.reason = "cancelled_before_claim"
                job.finished_at = now
                job.published_at = now
                job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
                job.save(
                    update_fields=[
                        "status",
                        "conclusion",
                        "reason",
                        "finished_at",
                        "published_at",
                        "log_expires_at",
                    ]
                )
                if job.attempt.status == "waiting":
                    job.attempt.status = "cancelled"
                    job.attempt.reason = "cancelled_before_claim"
                    job.attempt.save(update_fields=["status", "reason"])
                continue
            if job.created_at <= wait_cutoff:
                job.status = "failed"
                job.conclusion = "failure"
                job.reason = "capacity_timeout"
                job.finished_at = now
                job.published_at = now
                job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
                job.save(
                    update_fields=[
                        "status",
                        "conclusion",
                        "reason",
                        "finished_at",
                        "published_at",
                        "log_expires_at",
                    ]
                )
                if job.attempt.status == "waiting":
                    job.attempt.status = "failed"
                    job.attempt.reason = "capacity_timeout"
                    job.attempt.save(update_fields=["status", "reason"])
                continue
            if not admission.revalidate_attempt(job.attempt, allow_waiting=True):
                job.status = "cancelled"
                job.conclusion = "cancelled"
                job.reason = job.attempt.reason or "authority_revoked"
                job.finished_at = now
                job.save(update_fields=["status", "conclusion", "reason", "finished_at"])
                continue

            next_gen = (
                JobAttempt.objects.filter(job=job).aggregate(g=Max("generation"))["g"] or 0
            ) + 1
            claim = JobAttempt.objects.create(
                job=job,
                repo=job.repo,
                pool=pool,
                supervisor=supervisor,
                generation=next_gen,
                claim_id=secrets.token_hex(16),
                job_digest=job.job_digest,
                machine_id=machine_id,
                scope_id=scope_id,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                status="leased",
                reason="leased",
            )
            job.status = "leased"
            job.reason = "leased"
            job.save(update_fields=["status", "reason"])
            job.attempt.status = "leased"
            job.attempt.reason = "leased"
            job.attempt.save(update_fields=["status", "reason"])

            return {
                "job": {
                    "claim_id": claim.claim_id,
                    "generation": claim.generation,
                    "job_pk": job.pk,
                    "job_digest": job.job_digest,
                    "lease_seconds": LEASE_SECONDS,
                    "heartbeat_seconds": HEARTBEAT_SECONDS,
                    "lease_expires_at": claim.lease_expires_at,
                    "plan": job.plan,
                }
            }

        return {"job": None, "reason": "no_waiting_jobs"}


def issue_permit(supervisor, claim_id, *, message_id):
    """Reauthorize and release a single-use launch permit for an active leased claim."""
    if not isinstance(message_id, str) or not (1 <= len(message_id) <= 64):
        raise invalid("message_id is required.")
    if not getattr(settings, "ACTIONS_ENABLED", False):
        raise Problem(
            409,
            "actions_execution_disabled",
            "Actions execution is disabled on this installation.",
        )

    deferred_error = None
    response_payload = None

    with transaction.atomic():
        claim = (
            JobAttempt.objects.select_related("job", "job__attempt", "pool")
            .filter(claim_id=claim_id, supervisor=supervisor)
            .first()
        )
        if claim is None:
            raise missing()
        now = timezone.now()
        if claim.lease_expires_at <= now:
            raise Problem(409, "actions_lease_expired", "Claim lease has expired.")
        if claim.permit_id is not None:
            if (
                claim.permit_message_id == message_id
                and claim.permit_consumed_at is None
                and claim.status == "leased"
            ):
                return {
                    "permit_id": claim.permit_id,
                    "claim_id": claim.claim_id,
                    "generation": claim.generation,
                    "job_digest": claim.job_digest,
                    "lease_expires_at": claim.lease_expires_at,
                    "replayed": True,
                }
            raise Problem(
                409,
                "actions_permit_already_issued",
                "Single-use launch permit was already issued for this claim.",
            )

        if claim.status != "leased":
            raise Problem(409, "actions_claim_not_leased", "Claim is not in leased state.")
        if claim.job.cancel_requested or not claim.pool.enabled:
            reason = "cancelled_before_permit" if claim.job.cancel_requested else "pool_disabled"
            claim.status = "cancelled"
            claim.reason = reason
            claim.finished_at = now
            claim.save(update_fields=["status", "reason", "finished_at"])
            claim.job.status = "cancelled"
            claim.job.conclusion = "cancelled"
            claim.job.reason = reason
            claim.job.finished_at = now
            claim.job.published_at = now
            claim.job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
            claim.job.save(
                update_fields=[
                    "status",
                    "conclusion",
                    "reason",
                    "finished_at",
                    "published_at",
                    "log_expires_at",
                ]
            )
            claim.job.attempt.status = "cancelled"
            claim.job.attempt.reason = reason
            claim.job.attempt.save(update_fields=["status", "reason"])
            deferred_error = Problem(409, "actions_permit_denied", f"Launch permit denied ({reason}).")
        elif not admission.revalidate_attempt(claim.job.attempt, allow_active=True):
            reason = claim.job.attempt.reason or "authority_revoked"
            claim.status = "cancelled"
            claim.reason = reason
            claim.finished_at = now
            claim.save(update_fields=["status", "reason", "finished_at"])
            claim.job.status = "cancelled"
            claim.job.conclusion = "cancelled"
            claim.job.reason = reason
            claim.job.finished_at = now
            claim.job.save(update_fields=["status", "conclusion", "reason", "finished_at"])
            claim.job.attempt.status = "cancelled"
            claim.job.attempt.reason = reason
            claim.job.attempt.save(update_fields=["status", "reason"])
            deferred_error = Problem(
                409, "actions_authority_revoked", f"Authority revoked before launch ({reason})."
            )
        else:
            permit_id = secrets.token_hex(16)
            claim.permit_id = permit_id
            claim.permit_message_id = message_id
            claim.permit_issued_at = now
            claim.heartbeat_at = now
            claim.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
            claim.save(
                update_fields=[
                    "permit_id",
                    "permit_message_id",
                    "permit_issued_at",
                    "heartbeat_at",
                    "lease_expires_at",
                ]
            )
            response_payload = {
                "permit_id": permit_id,
                "claim_id": claim.claim_id,
                "generation": claim.generation,
                "job_digest": claim.job_digest,
                "lease_expires_at": claim.lease_expires_at,
                "replayed": False,
            }

    if deferred_error is not None:
        raise deferred_error
    return response_payload


def heartbeat(supervisor, claim_id, *, message_id):
    """Renew an active claim lease and relay cancel_requested to the supervisor."""
    if not isinstance(message_id, str) or not (1 <= len(message_id) <= 64):
        raise invalid("message_id is required.")
    with transaction.atomic():
        claim = (
            JobAttempt.objects.select_related("job", "pool")
            .filter(claim_id=claim_id, supervisor=supervisor)
            .first()
        )
        if claim is None:
            raise missing()
        now = timezone.now()
        if claim.status not in ("leased", "running", "cleaning", "cancelling"):
            raise Problem(409, "actions_claim_inactive", "Claim is no longer active.")
        if claim.lease_expires_at <= now:
            raise Problem(409, "actions_lease_expired", "Claim lease has expired.")
        claim.heartbeat_at = now
        claim.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        claim.save(update_fields=["heartbeat_at", "lease_expires_at"])
        return {
            "ok": True,
            "claim_id": claim.claim_id,
            "status": claim.status,
            "cancel_requested": bool(claim.job.cancel_requested or not claim.pool.enabled),
            "lease_expires_at": claim.lease_expires_at,
        }


def reconcile(*, repo=None, limit=MAX_RECONCILE_OPS, deadline_seconds=MAX_RECONCILE_SECONDS):
    """Fence expired leases, quarantine unverified resources, timeout stale waits, and purge expired logs.

    Runs safely even when `settings.ACTIONS_ENABLED` is False, bounded by at most
    32 operations and 30 seconds per invocation.
    """
    limit = max(1, min(int(limit), MAX_RECONCILE_OPS))
    deadline = time.monotonic() + min(float(deadline_seconds), MAX_RECONCILE_SECONDS)
    now = timezone.now()
    summary = {
        "fenced_claims": 0,
        "timed_out_waiting": 0,
        "purged_log_chunks": 0,
        "operations": 0,
    }

    def _has_budget():
        return summary["operations"] < limit and time.monotonic() < deadline

    # 1. Fence expired active claims and quarantine their machine/scope identities.
    expired_qs = JobAttempt.objects.select_related(
        "job", "job__attempt", "pool", "supervisor"
    ).filter(
        status__in=("leased", "running", "cleaning", "cancelling"),
        lease_expires_at__lte=now,
    )
    if repo is not None:
        expired_qs = expired_qs.filter(repo=repo)

    for claim in expired_qs.order_by("lease_expires_at")[:limit]:
        if not _has_budget():
            break
        with transaction.atomic():
            fresh = (
                JobAttempt.objects.select_related("job", "job__attempt", "pool", "supervisor")
                .filter(pk=claim.pk, status__in=("leased", "running", "cleaning", "cancelling"))
                .first()
            )
            if fresh is None or fresh.lease_expires_at > now:
                continue
            fresh.status = "fenced"
            fresh.reason = "lease_expired"
            fresh.finished_at = now
            fresh.save(update_fields=["status", "reason", "finished_at"])

            quarantine_resource(
                fresh.pool,
                fresh.supervisor,
                fresh,
                fresh.machine_id,
                fresh.scope_id,
                "lease_expired_unverified_teardown",
            )
            if fresh.job.status not in ("succeeded", "failed", "cancelled", "skipped"):
                fresh.job.status = "recovery_required"
                fresh.job.reason = "lease_expired"
                fresh.job.save(update_fields=["status", "reason"])
            if fresh.job.attempt.status not in ("succeeded", "failed", "cancelled", "invalidated", "rejected"):
                fresh.job.attempt.status = "recovery_required"
                fresh.job.attempt.reason = "lease_expired"
                fresh.job.attempt.save(update_fields=["status", "reason"])
            summary["fenced_claims"] += 1
            summary["operations"] += 1

    # 2. Fail waiting jobs that exceeded the 30-minute capacity wait budget.
    if _has_budget():
        wait_cutoff = now - timedelta(seconds=CAPACITY_WAIT_SECONDS)
        waiting_qs = ActionJob.objects.select_related("attempt").filter(
            status="waiting", created_at__lte=wait_cutoff
        )
        if repo is not None:
            waiting_qs = waiting_qs.filter(repo=repo)
        for job in waiting_qs.order_by("created_at")[: limit - summary["operations"]]:
            if not _has_budget():
                break
            with transaction.atomic():
                fresh_job = (
                    ActionJob.objects.select_related("attempt")
                    .filter(pk=job.pk, status="waiting")
                    .first()
                )
                if fresh_job is None:
                    continue
                fresh_job.status = "failed"
                fresh_job.conclusion = "failure"
                fresh_job.reason = "capacity_timeout"
                fresh_job.finished_at = now
                fresh_job.published_at = now
                fresh_job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
                fresh_job.save(
                    update_fields=[
                        "status",
                        "conclusion",
                        "reason",
                        "finished_at",
                        "published_at",
                        "log_expires_at",
                    ]
                )
                if fresh_job.attempt.status == "waiting":
                    fresh_job.attempt.status = "failed"
                    fresh_job.attempt.reason = "capacity_timeout"
                    fresh_job.attempt.save(update_fields=["status", "reason"])
                summary["timed_out_waiting"] += 1
                summary["operations"] += 1

    # 3. Purge expired log chunks in bounded batches.
    if _has_budget():
        chunk_qs = ActionLogChunk.objects.filter(
            purged=False, expires_at__isnull=False, expires_at__lte=now
        )
        if repo is not None:
            chunk_qs = chunk_qs.filter(job__repo=repo)
        chunk_ids = list(
            chunk_qs.order_by("expires_at").values_list("pk", flat=True)[
                : limit - summary["operations"]
            ]
        )
        for cid in chunk_ids:
            if not _has_budget():
                break
            with transaction.atomic():
                updated = ActionLogChunk.objects.filter(pk=cid, purged=False).update(
                    content="", purged=True
                )
                if updated:
                    summary["purged_log_chunks"] += 1
                    summary["operations"] += 1

    return summary


def resolve_recovery(job_pk, *, cleanup_verified, outcome="failed", reason="reconciled_after_proof"):
    """Finish a `recovery_required` job as failed or cancelled ONLY after teardown proof."""
    if not cleanup_verified:
        raise Problem(
            409,
            "actions_cleanup_unverified",
            "Cannot clear recovery_required or quarantine without verified teardown proof.",
        )
    if outcome not in ("failed", "cancelled"):
        raise invalid("Recovery terminal outcome must be 'failed' or 'cancelled'.")

    now = timezone.now()
    with transaction.atomic():
        job = ActionJob.objects.select_related("attempt").filter(pk=job_pk).first()
        if job is None:
            raise missing()
        if job.status != "recovery_required":
            raise Problem(409, "actions_not_in_recovery", "Job is not in recovery_required state.")

        conclusion = "cancelled" if outcome == "cancelled" else "failure"
        job.status = outcome
        job.conclusion = conclusion
        job.reason = reason
        job.finished_at = now
        job.published_at = now
        job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
        job.save(
            update_fields=[
                "status",
                "conclusion",
                "reason",
                "finished_at",
                "published_at",
                "log_expires_at",
            ]
        )
        if job.attempt.status == "recovery_required":
            job.attempt.status = outcome
            job.attempt.reason = reason
            job.attempt.save(update_fields=["status", "reason"])

        claim_ids = list(job.claims.values_list("pk", flat=True))
        JobAttempt.objects.filter(
            pk__in=claim_ids, status="recovery_required"
        ).update(
            status=outcome,
            reason=reason,
            cleanup_verified=True,
            finished_at=now,
        )
        ActionQuarantine.objects.filter(
            claim_id__in=claim_ids, resolved_at__isnull=True
        ).update(resolved_at=now)
        ActionLogChunk.objects.filter(job=job, published=False).update(
            published=True, expires_at=job.log_expires_at
        )
        return job
