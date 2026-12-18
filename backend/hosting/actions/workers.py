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
from django.db.models import Max, Q
from django.utils import timezone

from .. import artifact_store
from ..access import auth_required, digest, forbidden
from ..errors import Problem, invalid, missing
from ..models import (
    ActionJob,
    ActionLogChunk,
    ActionPool,
    ActionQuarantine,
    ActionSupervisor,
    JobAttempt,
)
from . import admission, cache_store, concurrency, environments, graph, grants, secret_store, validator

LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 10
CAPACITY_WAIT_SECONDS = 1800
MAX_RECONCILE_OPS = 32
MAX_RECONCILE_SECONDS = 30.0
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}\Z")
IMAGE_DIGEST_RE = re.compile(r"^(?:sha256:)?[a-f0-9]{64}\Z")


def compute_pool_policy_revision(
    *,
    name,
    tenant,
    trust_class,
    labels,
    eligible_repos,
    image_digest,
    protocol_version,
    egress_policy,
    vcpus,
    memory_mib,
    swap_mib,
    pids_max,
    scratch_mib,
    log_bytes_max,
    job_timeout_seconds,
    run_timeout_seconds,
    setup_timeout_seconds,
    cleanup_timeout_seconds,
):
    return validator.sha256_bytes(
        validator.canonical_json(
            {
                "name": name,
                "tenant": tenant,
                "trust_class": trust_class,
                "labels": sorted(set(str(x) for x in (labels or []))),
                "eligible_repos": sorted(set(str(x) for x in (eligible_repos or []))),
                "image_digest": image_digest,
                "protocol_version": int(protocol_version),
                "egress_policy": egress_policy,
                "vcpus": int(vcpus),
                "memory_mib": int(memory_mib),
                "swap_mib": int(swap_mib),
                "pids_max": int(pids_max),
                "scratch_mib": int(scratch_mib),
                "log_bytes_max": int(log_bytes_max),
                "job_timeout_seconds": int(job_timeout_seconds),
                "run_timeout_seconds": int(run_timeout_seconds),
                "setup_timeout_seconds": int(setup_timeout_seconds),
                "cleanup_timeout_seconds": int(cleanup_timeout_seconds),
            }
        ).encode("utf-8")
    )


def _pool_allows_job(pool, job):
    if job.runner_label not in (pool.labels or []):
        return False
    eligible = pool.eligible_repos or []
    if "*" in eligible:
        return True
    return job.repo_id in {int(r) for r in eligible if str(r).isdigit()}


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
    protocol_version=1,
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
    policy_revision = compute_pool_policy_revision(
        name=name,
        tenant=tenant,
        trust_class=trust_class,
        labels=labels,
        eligible_repos=eligible_repos,
        image_digest=image_digest,
        protocol_version=protocol_version,
        egress_policy=egress_policy,
        vcpus=vcpus,
        memory_mib=memory_mib,
        swap_mib=0,
        pids_max=pids_max,
        scratch_mib=scratch_mib,
        log_bytes_max=log_bytes_max,
        job_timeout_seconds=job_timeout_seconds,
        run_timeout_seconds=run_timeout_seconds,
        setup_timeout_seconds=setup_timeout_seconds,
        cleanup_timeout_seconds=cleanup_timeout_seconds,
    )
    pool, _ = ActionPool.objects.update_or_create(
        name=name,
        defaults={
            "enabled": bool(enabled),
            "tenant": tenant,
            "trust_class": trust_class,
            "labels": list(labels),
            "eligible_repos": list(eligible_repos),
            "image_digest": image_digest,
            "protocol_version": protocol_version,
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
            "policy_revision": policy_revision,
        },
    )
    return pool


def enroll_supervisor(pool, name, *, machine_id):
    """Enroll a supervisor bound to a durable `machine_id` and return `(supervisor, raw_token)` once."""
    if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
        raise invalid("Supervisor name must be lowercase alphanumeric/hyphen/underscore.")
    if not isinstance(machine_id, str) or not ID_RE.fullmatch(machine_id):
        raise invalid("Supervisor requires a durable machine_id.")
    raw_token = secrets.token_urlsafe(32)
    supervisor = ActionSupervisor.objects.create(
        pool=pool,
        name=name,
        machine_id=machine_id,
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
    if not enforcement.get("io_controller"):
        raise Problem(400, "actions_enforcement_unverified", "cgroup v2 io enforcement is required.")
    if not enforcement.get("scratch_enforced"):
        raise Problem(400, "actions_enforcement_unverified", "Scratch storage limit enforcement is required.")
    if not enforcement.get("effective_limits_verified"):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            "Effective in-scope limit verification is required.",
        )
    if pool.egress_policy == "deny" and not enforcement.get("network_deny"):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            "Kernel-enforced network denial is required for this pool.",
        )
    if pool.egress_policy == "gateway_only" and not (
        enforcement.get("gateway_only") or enforcement.get("network_deny")
    ):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            "Gateway-only egress confinement is required for this pool.",
        )
    pids_max = enforcement.get("pids_max")
    memory_mib = enforcement.get("memory_mib")
    scratch_mib = enforcement.get("scratch_mib")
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
    if not isinstance(scratch_mib, int) or not (1 <= scratch_mib <= pool.scratch_mib):
        raise Problem(
            400,
            "actions_enforcement_unverified",
            f"Enforced scratch_mib must be between 1 and {pool.scratch_mib}.",
        )


def _is_quarantined(pool, supervisor, machine_id, scope_id):
    return ActionQuarantine.objects.filter(
        Q(supervisor=supervisor)
        | Q(pool=pool, machine_id=machine_id)
        | Q(pool=pool, scope_id=scope_id),
        resolved_at__isnull=True,
    ).exists()


def quarantine_resource(pool, supervisor, claim, machine_id, scope_id, reason):
    existing = ActionQuarantine.objects.filter(
        pool=pool,
        supervisor=supervisor,
        claim=claim,
        machine_id=machine_id,
        scope_id=scope_id,
        resolved_at__isnull=True,
    ).first()
    if existing is not None:
        return existing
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
    """Claim one eligible waiting ActionJob bound to this pool's current policy revision."""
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
    if machine_id != supervisor.machine_id:
        raise Problem(
            409,
            "actions_machine_mismatch",
            "Supervisor machine_id does not match its enrolled durable machine identity.",
        )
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
            "Measured image digest does not match enrolled pool image_digest.",
        )

    _check_enforcement(pool, enforcement)

    finished = []
    claimed = None
    with transaction.atomic():
        if _is_quarantined(pool, supervisor, machine_id, scope_id):
            raise Problem(
                409,
                "actions_resource_quarantined",
                "Supervisor, machine, or scope identity is quarantined pending verified cleanup.",
            )

        active_in_pool = JobAttempt.objects.filter(
            pool=pool,
            status__in=("leased", "running", "cleaning", "cancelling", "recovery_required"),
        ).count()
        if active_in_pool >= pool.max_concurrent_jobs:
            return {"job": None, "reason": "pool_at_capacity"}

        now = timezone.now()
        wait_cutoff = now - timedelta(seconds=CAPACITY_WAIT_SECONDS)
        eligible_repos = pool.eligible_repos or []

        # Filter by exact pool, labels, and repository eligibility in SQL before limiting candidates.
        qs = ActionJob.objects.select_related("attempt", "repo", "pool").filter(
            status="waiting",
            pool=pool,
            runner_label__in=(pool.labels or []),
        ).exclude(concurrency_slots__status="pending")
        qs = environments.held(qs, now)
        if "*" not in eligible_repos:
            repo_ids = [int(r) for r in eligible_repos if str(r).isdigit()]
            if not repo_ids:
                return {"job": None, "reason": "no_waiting_jobs"}
            qs = qs.filter(repo_id__in=repo_ids)

        for job in qs.order_by("id")[:16]:
            # An earlier iteration's fail-fast may already have cancelled this candidate.
            job.refresh_from_db(fields=["status", "reason", "cancel_requested", "conclusion", "finished_at"])
            if job.status != "waiting":
                continue
            if job.pool_policy_revision != pool.policy_revision:
                job.status = "cancelled"
                job.conclusion = "cancelled"
                job.reason = "pool_policy_changed"
                job.finished_at = now
                job.save(update_fields=["status", "conclusion", "reason", "finished_at"])
                graph.refresh_attempt(job.attempt)
                finished.append(job.attempt_id)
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
                graph.refresh_attempt(job.attempt)
                finished.append(job.attempt_id)
                continue
            max_parallel = (job.plan or {}).get("max_parallel")
            if isinstance(max_parallel, int) and graph.active_siblings(job) >= max_parallel:
                # Waiting for a sibling slot is not a capacity wait, so no capacity timeout here.
                continue
            run_deadline = concurrency.run_started_at(job.attempt) + timedelta(seconds=pool.run_timeout_seconds)
            if graph.capacity_wait_started_at(job) <= wait_cutoff or now >= run_deadline:
                timeout_reason = "run_timeout" if now >= run_deadline else "capacity_timeout"
                job.status = "failed"
                job.conclusion = "failure"
                job.reason = timeout_reason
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
                graph.fail_fast(job, now)
                graph.refresh_attempt(job.attempt)
                finished.append(job.attempt_id)
                continue
            refused = environments.recheck(job, now)
            if refused is not None:
                environments.fail(job, refused, now, status=environments.gate_ending(refused))
                finished.append(job.attempt_id)
                continue
            # Sibling jobs may already have moved the attempt past waiting.
            if not admission.revalidate_attempt(job.attempt, allow_active=True, allow_recovery=True):
                job.status = "cancelled"
                job.conclusion = "cancelled"
                job.reason = job.attempt.reason or "authority_revoked"
                job.finished_at = now
                job.save(update_fields=["status", "conclusion", "reason", "finished_at"])
                graph.refresh_attempt(job.attempt)
                finished.append(job.attempt_id)
                continue

            next_gen = (
                JobAttempt.objects.filter(job=job).aggregate(g=Max("generation"))["g"] or 0
            ) + 1
            setup_deadline = min(
                now + timedelta(seconds=pool.setup_timeout_seconds),
                concurrency.run_started_at(job.attempt) + timedelta(seconds=pool.run_timeout_seconds),
            )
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
                lease_expires_at=min(now + timedelta(seconds=LEASE_SECONDS), setup_deadline),
                status="leased",
                reason="leased",
            )
            job.status = "leased"
            job.reason = "leased"
            job.save(update_fields=["status", "reason"])
            graph.refresh_attempt(job.attempt)

            claimed = {
                "job": {
                    "claim_id": claim.claim_id,
                    "generation": claim.generation,
                    "job_pk": job.pk,
                    "job_digest": job.job_digest,
                    "lease_seconds": LEASE_SECONDS,
                    "heartbeat_seconds": HEARTBEAT_SECONDS,
                    "lease_expires_at": claim.lease_expires_at,
                    "plan": {**job.plan, "vars": environments.job_vars(job)},
                }
            }
            break

    for attempt_id in dict.fromkeys(finished):
        graph.advance_quietly(attempt_id)
    if claimed is not None:
        return claimed
    return {"job": None, "reason": "no_waiting_jobs"}


def _deny_unconsumed_claim(claim, now, reason, *, publish_cancel=False):
    grants.revoke_claim_grants(claim, reason)
    if claim.status in ("leased", "cancelling"):
        claim.status = "cancelled"
        claim.reason = reason
        claim.finished_at = now
        claim.save(update_fields=["status", "reason", "finished_at"])
    job = claim.job
    if job.status in ("leased", "cancelling"):
        job.status = "cancelled"
        job.conclusion = "cancelled"
        job.reason = reason
        job.finished_at = now
        fields = ["status", "conclusion", "reason", "finished_at"]
        if publish_cancel:
            job.published_at = now
            job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
            fields.extend(["published_at", "log_expires_at"])
        job.save(update_fields=fields)
    graph.refresh_attempt(job.attempt)


def issue_permit(supervisor, claim_id, *, message_id):
    """Reauthorize and release (or idempotently replay) a single-use launch permit."""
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
        setup_deadline = min(
            claim.created_at + timedelta(seconds=claim.pool.setup_timeout_seconds),
            concurrency.run_started_at(claim.job.attempt) + timedelta(seconds=claim.pool.run_timeout_seconds),
        )

        # Explicit response when cancelled before launch (including between claim and permit).
        if claim.status == "cancelled" or (claim.job.cancel_requested and claim.permit_consumed_at is None):
            _deny_unconsumed_claim(claim, now, "cancelled_before_permit", publish_cancel=True)
            deferred_error = Problem(
                409, "actions_permit_denied", "Launch permit denied (cancelled_before_permit)."
            )
        elif now >= setup_deadline:
            raise Problem(409, "actions_setup_timeout", "Setup timeout expired before launch permit.")
        elif claim.lease_expires_at <= now:
            raise Problem(409, "actions_lease_expired", "Claim lease has expired.")
        elif claim.permit_consumed_at is not None or (
            claim.permit_id is not None and claim.permit_message_id != message_id
        ):
            raise Problem(
                409,
                "actions_permit_already_issued",
                "Single-use launch permit was already issued for this claim.",
            )
        elif claim.status != "leased":
            raise Problem(409, "actions_claim_not_leased", "Claim is not in leased state.")
        elif not claim.pool.enabled:
            _deny_unconsumed_claim(claim, now, "pool_disabled", publish_cancel=True)
            deferred_error = Problem(
                409, "actions_permit_denied", "Launch permit denied (pool_disabled)."
            )
        elif claim.job.pool_policy_revision != claim.pool.policy_revision or not _pool_allows_job(
            claim.pool, claim.job
        ):
            _deny_unconsumed_claim(claim, now, "pool_policy_changed", publish_cancel=False)
            deferred_error = Problem(
                409, "actions_permit_denied", "Launch permit denied (pool_policy_changed)."
            )
        elif not admission.revalidate_attempt(claim.job.attempt, allow_active=True):
            reason = claim.job.attempt.reason or "authority_revoked"
            _deny_unconsumed_claim(claim, now, reason, publish_cancel=False)
            deferred_error = Problem(
                409, "actions_authority_revoked", f"Authority revoked before launch ({reason})."
            )
        elif (refused := environments.recheck(claim.job, now)) is not None:
            # The approval no longer matches: nothing launched, so the job fails before any
            # credential is issued.
            grants.revoke_claim_grants(claim, refused)
            claim.status = "cancelled"
            claim.reason = refused
            claim.finished_at = now
            claim.save(update_fields=["status", "reason", "finished_at"])
            environments.fail(claim.job, refused, now, status=environments.gate_ending(refused))
            attempt_id = claim.job.attempt_id
            transaction.on_commit(lambda: graph.advance_quietly(attempt_id))
            deferred_error = Problem(409, "actions_permit_denied", f"Launch permit denied ({refused}).")
        elif (delivery := secret_store.deliver(claim.job)).refused is not None:
            # Same ending as a refused recheck: the job fails before any credential is issued.
            grants.revoke_claim_grants(claim, delivery.refused)
            claim.status = "cancelled"
            claim.reason = delivery.refused
            claim.finished_at = now
            claim.save(update_fields=["status", "reason", "finished_at"])
            # The approval itself still holds, so an approved gate stays approved.
            environments.fail(claim.job, delivery.refused, now, status="approved")
            attempt_id = claim.job.attempt_id
            transaction.on_commit(lambda: graph.advance_quietly(attempt_id))
            deferred_error = Problem(
                409, "actions_permit_denied", f"Launch permit denied ({delivery.refused})."
            )
        elif claim.permit_id is not None:
            # All current authority/pool/policy checks passed; safe to replay unconsumed permit.
            # Only token digests are stored, so a replay rotates to fresh grants (revoking the
            # undelivered ones) instead of returning a permit the worker cannot authenticate with.
            response_payload = {
                "permit_id": claim.permit_id,
                "claim_id": claim.claim_id,
                "generation": claim.generation,
                "job_digest": claim.job_digest,
                "lease_expires_at": claim.lease_expires_at,
                "replayed": True,
                "grants": _permit_grants(claim, delivery.values),
            }
        else:
            permit_id = secrets.token_hex(16)
            claim.permit_id = permit_id
            claim.permit_message_id = message_id
            claim.permit_issued_at = now
            claim.heartbeat_at = now
            claim.lease_expires_at = min(now + timedelta(seconds=LEASE_SECONDS), setup_deadline)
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
                "grants": _permit_grants(claim, delivery.values),
            }

    if deferred_error is not None:
        raise deferred_error
    return response_payload


def _permit_grants(claim, secret_values):
    """The permit's credentials. Secret values travel only here, never in the plan or claim."""
    issued = grants.issue_claim_grants(
        claim,
        scopes=(claim.job.plan or {}).get("permissions") or grants.DEFAULT_JOB_PERMISSIONS,
        audience="local-compat",
    )
    payload = {
        "github_token": issued["api_token"],
        "github_token_expires_at": issued["api_grant"].expires_at.isoformat(),
        "transfer_token": issued["transfer_token"],
        "transfer_token_expires_at": issued["transfer_grant"].expires_at.isoformat(),
        "runtime_token": issued["runtime_token"],
        "runtime_token_expires_at": issued["runtime_grant"].expires_at.isoformat(),
        "scopes": issued["api_grant"].scopes,
        "secrets": secret_values,
    }
    if issued["oidc_token"] is not None:
        payload["oidc_token"] = issued["oidc_token"]
    return payload


def heartbeat(supervisor, claim_id, *, message_id):
    """Renew an active claim lease up to job/run deadline and relay cancellation/timeout."""
    if not isinstance(message_id, str) or not (1 <= len(message_id) <= 64):
        raise invalid("message_id is required.")
    with transaction.atomic():
        claim = (
            JobAttempt.objects.select_related("job", "job__attempt", "pool")
            .filter(claim_id=claim_id, supervisor=supervisor)
            .first()
        )
        if claim is None:
            raise missing()
        now = timezone.now()
        if claim.status not in ("leased", "running", "cleaning", "cancelling"):
            raise Problem(409, "actions_claim_inactive", "Claim is no longer active.")

        timed_out = False
        if claim.job_deadline_at is not None:
            hard_stop = claim.job_deadline_at + timedelta(seconds=claim.pool.cleanup_timeout_seconds)
            if now >= hard_stop:
                raise Problem(409, "actions_job_deadline_exceeded", "Job and cleanup deadlines expired.")
        else:
            setup_deadline = min(
                claim.created_at + timedelta(seconds=claim.pool.setup_timeout_seconds),
                concurrency.run_started_at(claim.job.attempt) + timedelta(seconds=claim.pool.run_timeout_seconds),
            )
            if now >= setup_deadline:
                raise Problem(409, "actions_setup_timeout", "Setup timeout expired before launch.")

        if claim.lease_expires_at <= now:
            raise Problem(409, "actions_lease_expired", "Claim lease has expired.")

        if claim.job_deadline_at is not None:
            hard_stop = claim.job_deadline_at + timedelta(seconds=claim.pool.cleanup_timeout_seconds)
            if now >= claim.job_deadline_at:
                timed_out = True
                if not claim.job.cancel_requested:
                    claim.job.cancel_requested = True
                    if claim.job.status in ("leased", "running"):
                        claim.job.status = "cancelling"
                        claim.job.reason = "job_timeout"
                    claim.job.save(update_fields=["cancel_requested", "status", "reason"])
                if claim.status in ("leased", "running"):
                    claim.status = "cancelling"
                    claim.reason = "job_timeout"
                graph.refresh_attempt(claim.job.attempt)
            next_lease = min(now + timedelta(seconds=LEASE_SECONDS), hard_stop)
        else:
            next_lease = min(now + timedelta(seconds=LEASE_SECONDS), setup_deadline)

        claim.heartbeat_at = now
        claim.lease_expires_at = next_lease
        claim.save(update_fields=["heartbeat_at", "lease_expires_at", "status", "reason"])
        return {
            "ok": True,
            "claim_id": claim.claim_id,
            "status": claim.status,
            "cancel_requested": bool(claim.job.cancel_requested or not claim.pool.enabled or timed_out),
            "timed_out": timed_out,
            "lease_expires_at": claim.lease_expires_at,
        }


def reconcile(*, repo=None, limit=MAX_RECONCILE_OPS, deadline_seconds=MAX_RECONCILE_SECONDS):
    """Fence expired leases/deadlines, quarantine unverified resources, timeout stale waits, purge expired logs,
    close abandoned artifact uploads, and expire and collect dependency caches.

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
        "artifact_uploads": 0,
        "cache_entries": 0,
        "advanced_graphs": 0,
        "concurrency_slots": 0,
        "environment_gates": 0,
        "operations": 0,
    }
    advanced = []

    def _has_budget():
        return summary["operations"] < limit and time.monotonic() < deadline

    active_qs = JobAttempt.objects.select_related(
        "job", "job__attempt", "pool", "supervisor"
    ).filter(status__in=("leased", "running", "cleaning", "cancelling"))
    if repo is not None:
        active_qs = active_qs.filter(repo=repo)

    for claim in active_qs.order_by("lease_expires_at")[:limit]:
        if not _has_budget():
            break
        hard_deadline_past = (
            claim.job_deadline_at is not None
            and now >= claim.job_deadline_at + timedelta(seconds=claim.pool.cleanup_timeout_seconds)
        )
        setup_deadline_past = (
            claim.permit_consumed_at is None
            and now
            >= min(
                claim.created_at + timedelta(seconds=claim.pool.setup_timeout_seconds),
                concurrency.run_started_at(claim.job.attempt) + timedelta(seconds=claim.pool.run_timeout_seconds),
            )
        )
        if claim.lease_expires_at > now and not hard_deadline_past and not setup_deadline_past:
            continue
        with transaction.atomic():
            fresh = (
                JobAttempt.objects.select_related("job", "job__attempt", "pool", "supervisor")
                .filter(pk=claim.pk, status__in=("leased", "running", "cleaning", "cancelling"))
                .first()
            )
            if fresh is None:
                continue
            fresh_hard_past = (
                fresh.job_deadline_at is not None
                and now >= fresh.job_deadline_at + timedelta(seconds=fresh.pool.cleanup_timeout_seconds)
            )
            fresh_setup_past = (
                fresh.permit_consumed_at is None
                and now
                >= min(
                    fresh.created_at + timedelta(seconds=fresh.pool.setup_timeout_seconds),
                    concurrency.run_started_at(fresh.job.attempt) + timedelta(seconds=fresh.pool.run_timeout_seconds),
                )
            )
            if fresh.lease_expires_at > now and not fresh_hard_past and not fresh_setup_past:
                continue
            if fresh_hard_past:
                reason = "job_deadline_expired"
            elif fresh_setup_past:
                reason = "setup_timeout_expired"
            else:
                reason = "lease_expired"
            fresh.status = "fenced"
            fresh.reason = reason
            fresh.finished_at = now
            fresh.save(update_fields=["status", "reason", "finished_at"])
            grants.revoke_claim_grants(fresh, reason)

            quarantine_resource(
                fresh.pool,
                fresh.supervisor,
                fresh,
                fresh.machine_id,
                fresh.scope_id,
                f"{reason}_unverified_teardown",
            )
            if fresh.job.status not in ("succeeded", "failed", "cancelled", "skipped"):
                fresh.job.status = "recovery_required"
                fresh.job.reason = reason
                fresh.job.save(update_fields=["status", "reason"])
            graph.refresh_attempt(fresh.job.attempt)
            summary["fenced_claims"] += 1
            summary["operations"] += 1

    if _has_budget():
        expired = environments.expire(repo=repo, limit=limit - summary["operations"], now=now)
        summary["environment_gates"] += len(expired)
        summary["operations"] += len(expired)
        advanced.extend(expired)

    if _has_budget():
        changed = concurrency.sweep(repo=repo, limit=limit - summary["operations"], now=now)
        summary["concurrency_slots"] += changed
        summary["operations"] += changed

    if _has_budget():
        wait_cutoff = now - timedelta(seconds=CAPACITY_WAIT_SECONDS)
        waiting_qs = (
            ActionJob.objects.select_related("attempt")
            .filter(status="waiting", created_at__lte=wait_cutoff)
            .exclude(concurrency_slots__status="pending")
        )
        # A job still held by its environment is not waiting for capacity.
        waiting_qs = environments.held(waiting_qs, now)
        if repo is not None:
            waiting_qs = waiting_qs.filter(repo=repo)
        # Jobs held back by max-parallel are skipped without an operation, so scan past them.
        for job in waiting_qs.order_by("created_at")[: limit * 4]:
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
                max_parallel = (fresh_job.plan or {}).get("max_parallel")
                if isinstance(max_parallel, int) and graph.active_siblings(fresh_job) >= max_parallel:
                    continue
                if graph.capacity_wait_started_at(fresh_job) > wait_cutoff:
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
                graph.fail_fast(fresh_job, now)
                graph.refresh_attempt(fresh_job.attempt)
                advanced.append(fresh_job.attempt_id)
                summary["timed_out_waiting"] += 1
                summary["operations"] += 1

    if _has_budget():
        # Jobs waiting for a job-level group are invisible to polls, so their run deadline is
        # enforced here.
        pool_ids = (
            ActionJob.objects.filter(status="waiting", concurrency_slots__status="pending")
            .values_list("pool_id", flat=True)
            .distinct()
        )
        if repo is not None:
            pool_ids = pool_ids.filter(repo=repo)
        for pool in ActionPool.objects.filter(pk__in=list(pool_ids)).order_by("pk"):
            if not _has_budget():
                break
            started_cutoff = now - timedelta(seconds=pool.run_timeout_seconds)
            overdue = ActionJob.objects.filter(
                status="waiting",
                pool=pool,
                concurrency_slots__status="pending",
                attempt__created_at__lte=started_cutoff,
            ).exclude(
                # A run's deadline starts when it acquired its workflow group; filtering on it here
                # keeps runs that started late from filling the scan window ahead of overdue ones.
                attempt_id__in=concurrency.ActionConcurrency.objects.filter(
                    job__isnull=True, acquired_at__gt=started_cutoff
                ).values("attempt_id")
            )
            if repo is not None:
                overdue = overdue.filter(repo=repo)
            # A job its environment still holds has not started its run deadline; its group
            # queue keeps its own CONCURRENCY_MAX_WAIT_SECONDS limit in concurrency.sweep.
            overdue = environments.held(overdue, now)
            for job in overdue.order_by("attempt__created_at", "id")[: limit * 4]:
                if not _has_budget():
                    break
                with transaction.atomic():
                    fresh_job = (
                        ActionJob.objects.select_related("attempt")
                        .filter(pk=job.pk, status="waiting")
                        .first()
                    )
                    if (
                        fresh_job is None
                        or not environments.held(ActionJob.objects.filter(pk=fresh_job.pk), now).exists()
                        or concurrency.run_started_at(fresh_job.attempt) > started_cutoff
                    ):
                        continue
                    for slot in fresh_job.concurrency_slots.filter(status="pending"):
                        concurrency.cancel_slot(slot, "run_timeout", now)
                    graph.finish_waiting(fresh_job, "failed", "failure", "run_timeout", now)
                    graph.fail_fast(fresh_job, now)
                    graph.refresh_attempt(fresh_job.attempt)
                    advanced.append(fresh_job.attempt_id)
                    summary["timed_out_waiting"] += 1
                    summary["operations"] += 1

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

    if _has_budget():
        done = artifact_store.reconcile(repo=repo, limit=limit - summary["operations"], deadline=deadline)
        summary["artifact_uploads"] += done
        summary["operations"] += done

    if _has_budget():
        done = cache_store.reconcile(repo=repo, limit=limit - summary["operations"], deadline=deadline)
        summary["cache_entries"] += done
        summary["operations"] += done

    # Create jobs whose needs settled while the evaluator was unavailable, or after timeouts above.
    if _has_budget():
        pending = list(dict.fromkeys(advanced))
        pending += [
            a for a in graph.incomplete_attempt_ids(repo=repo, limit=limit - summary["operations"])
            if a not in pending
        ]
        for attempt_id in pending:
            if not _has_budget():
                break
            graph.advance_quietly(attempt_id)
            summary["advanced_graphs"] += 1
            summary["operations"] += 1

    return summary


def resolve_recovery(
    job_pk, *, cleanup_proof, outcome="failed", reason="reconciled_after_proof"
):
    """Finish a `recovery_required` job ONLY with verified resource teardown proof and reauthorization.

    Logs are published ONLY if `admission.revalidate_attempt` confirms active
    authority at recovery time.
    """
    if (
        not isinstance(cleanup_proof, dict)
        or cleanup_proof.get("workspace_removed") is not True
        or cleanup_proof.get("scope_stopped") is not True
        or cleanup_proof.get("residual_processes") != 0
        or not isinstance(cleanup_proof.get("verified_by"), str)
        or not cleanup_proof["verified_by"].strip()
    ):
        raise Problem(
            409,
            "actions_cleanup_unverified",
            "Recovery requires structured cleanup_proof attesting workspace removal, stopped scope, zero residual processes, and verifier identity.",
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

        claims = list(job.claims.order_by("-generation"))
        if claims:
            latest_claim = claims[0]
            if (
                cleanup_proof.get("machine_id") != latest_claim.machine_id
                or cleanup_proof.get("scope_id") != latest_claim.scope_id
            ):
                raise Problem(
                    409,
                    "actions_cleanup_proof_mismatch",
                    "cleanup_proof machine_id and scope_id must match the quarantined claim.",
                )

        authority_ok = admission.revalidate_attempt(
            job.attempt, allow_active=True, allow_recovery=True
        )

        conclusion = "cancelled" if outcome == "cancelled" else "failure"
        job.status = outcome
        job.conclusion = conclusion
        job.reason = reason
        job.finished_at = now
        job_fields = ["status", "conclusion", "reason", "finished_at"]
        if authority_ok:
            job.published_at = now
            job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
            job_fields.extend(["published_at", "log_expires_at"])
        job.save(update_fields=job_fields)

        graph.fail_fast(job, now)
        graph.refresh_attempt(job.attempt)

        claim_ids = [c.pk for c in claims]
        JobAttempt.objects.filter(
            pk__in=claim_ids, status="recovery_required"
        ).update(
            status=outcome,
            reason=reason,
            cleanup_verified=True,
            cleanup_proof=cleanup_proof,
            finished_at=now,
        )
        ActionQuarantine.objects.filter(
            claim_id__in=claim_ids, resolved_at__isnull=True
        ).update(resolved_at=now)

        if authority_ok and job.published_at is not None:
            ActionLogChunk.objects.filter(job=job, published=False).update(
                published=True, expires_at=job.log_expires_at
            )
    graph.advance_quietly(job.attempt_id)
    return job
