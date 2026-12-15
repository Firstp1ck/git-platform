"""Exclusive owner of ActionStep, ActionObservation, ActionLogChunk, and terminal result derivation.

Only the control plane derives terminal job and attempt status after verifying
the full expected step sequence, authenticated supervisor identity, active
claim generation, cleanup proof, and revalidated authorization.
"""

import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from ..errors import Problem, invalid, missing
from ..models import (
    ACTION_OBSERVATION_KINDS,
    ActionLogChunk,
    ActionObservation,
    ActionStep,
    JobAttempt,
)
from . import admission, validator, workers

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def sanitize_log_text(raw):
    """Strip ANSI escapes and unsafe control characters while preserving tabs and newlines."""
    if not isinstance(raw, str):
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = ANSI_ESCAPE_RE.sub("", text)
    text = CONTROL_CHAR_RE.sub("", text)
    return text


def _append_log_chunk(claim, *, phase, step_ordinal, text):
    """Append a bounded sanitized log chunk (unpublished until cleanup + final checks)."""
    clean = sanitize_log_text(text)
    if not clean:
        return None
    max_bytes = claim.pool.log_bytes_max
    used = (
        ActionLogChunk.objects.filter(claim=claim).aggregate(total=Sum("byte_length"))["total"]
        or 0
    )
    remaining = max(0, max_bytes - used)
    raw_bytes = clean.encode("utf-8")
    truncated = False
    if remaining == 0:
        # Record a single truncation marker if not already truncated.
        last = ActionLogChunk.objects.filter(claim=claim).order_by("-seq").first()
        if last is not None and last.truncated:
            return None
        clean = "[log truncated: exceeded job log byte limit]\n"
        raw_bytes = clean.encode("utf-8")
        truncated = True
    elif len(raw_bytes) > remaining:
        clean = raw_bytes[:remaining].decode("utf-8", errors="ignore")
        if not clean.endswith("\n"):
            clean += "\n"
        clean += "[log truncated: exceeded job log byte limit]\n"
        raw_bytes = clean.encode("utf-8")
        truncated = True

    last = ActionLogChunk.objects.filter(claim=claim).order_by("-seq").first()
    next_seq = (last.seq if last is not None else 0) + 1
    line_start = (last.line_start + last.line_count) if last is not None else 1
    line_count = clean.count("\n") + (0 if clean.endswith("\n") else 1)

    return ActionLogChunk.objects.create(
        job=claim.job,
        claim=claim,
        phase=phase,
        step_ordinal=step_ordinal,
        seq=next_seq,
        line_start=line_start,
        line_count=line_count,
        content=clean,
        byte_length=len(raw_bytes),
        truncated=truncated,
        published=False,
        expires_at=None,
    )


def _enter_recovery(claim, reason, quarantine_reason):
    now = timezone.now()
    if claim.status not in ("completed", "failed", "cancelled", "fenced"):
        claim.status = "recovery_required"
        claim.reason = reason
        claim.save(update_fields=["status", "reason"])
    job = claim.job
    if job.status not in ("succeeded", "failed", "cancelled", "skipped"):
        job.status = "recovery_required"
        job.reason = reason
        job.save(update_fields=["status", "reason"])
    attempt = job.attempt
    if attempt.status not in ("succeeded", "failed", "cancelled", "invalidated", "rejected"):
        attempt.status = "recovery_required"
        attempt.reason = reason
        attempt.save(update_fields=["status", "reason"])
    workers.quarantine_resource(
        claim.pool,
        claim.supervisor,
        claim,
        claim.machine_id,
        claim.scope_id,
        quarantine_reason,
    )
    return now


def _expected_step_map(job):
    steps = (job.plan or {}).get("steps") or []
    return {int(s["ordinal"]): s for s in steps}


def record_observation(
    supervisor,
    claim_id,
    *,
    sequence,
    message_id,
    kind,
    job_digest,
    machine_id,
    scope_id,
    payload,
):
    """Ingest one authenticated observation frame, deduplicating identical retries and failing conflicts."""
    if not isinstance(sequence, int) or sequence <= 0:
        raise invalid("sequence must be a positive integer.")
    if not isinstance(message_id, str) or not (1 <= len(message_id) <= 64):
        raise invalid("message_id is required.")
    if kind not in ACTION_OBSERVATION_KINDS:
        raise invalid(f"Unsupported observation kind {kind!r}.")
    if not isinstance(payload, dict):
        raise invalid("Observation payload must be a JSON object.")

    payload_digest = validator.sha256_bytes(
        validator.canonical_json(payload).encode("utf-8")
    )

    deferred_error = None
    response_payload = None

    with transaction.atomic():
        claim = (
            JobAttempt.objects.select_related("job", "job__attempt", "pool", "supervisor")
            .filter(claim_id=claim_id, supervisor=supervisor)
            .first()
        )
        if claim is None:
            raise missing()

        if (
            job_digest != claim.job_digest
            or machine_id != claim.machine_id
            or scope_id != claim.scope_id
        ):
            raise Problem(
                409,
                "actions_observation_identity_mismatch",
                "Observation identity does not match the leased claim.",
            )

        # 1. Deduplicate identical retries (lost response recovery) and reject conflicting frames.
        existing = ActionObservation.objects.filter(claim=claim, sequence=sequence).first()
        if existing is not None:
            if (
                existing.message_id == message_id
                and existing.kind == kind
                and existing.payload_digest == payload_digest
            ):
                return {
                    "ok": True,
                    "deduplicated": True,
                    "sequence": sequence,
                    "claim_status": claim.status,
                    "job_status": claim.job.status,
                    "cancel_requested": bool(claim.job.cancel_requested),
                }
            _enter_recovery(
                claim,
                "conflicting_observation",
                f"conflicting_observation_seq_{sequence}",
            )
            deferred_error = Problem(
                409,
                "actions_observation_conflict",
                "Conflicting observation received for an already-recorded sequence number.",
            )
        else:
            now = timezone.now()
            if claim.status not in ("leased", "running", "cleaning", "cancelling"):
                raise Problem(
                    409,
                    "actions_claim_inactive",
                    f"Stale claim cannot accept observations (status={claim.status}).",
                )
            if claim.lease_expires_at <= now:
                raise Problem(409, "actions_lease_expired", "Claim lease has expired.")

            if sequence != claim.last_sequence + 1:
                _enter_recovery(
                    claim,
                    "observation_sequence_gap",
                    f"sequence_gap_expected_{claim.last_sequence + 1}_got_{sequence}",
                )
                deferred_error = Problem(
                    409,
                    "actions_sequence_gap",
                    f"Expected sequence {claim.last_sequence + 1}, got {sequence}.",
                )
            else:
                ActionObservation.objects.create(
                    claim=claim,
                    sequence=sequence,
                    message_id=message_id,
                    kind=kind,
                    payload_digest=payload_digest,
                    payload=payload,
                )
                claim.last_sequence = sequence
                claim.heartbeat_at = now
                claim.lease_expires_at = now + timedelta(seconds=workers.LEASE_SECONDS)
                claim.save(update_fields=["last_sequence", "heartbeat_at", "lease_expires_at"])

                job = claim.job
                attempt = job.attempt
                expected_map = _expected_step_map(job)

                if kind == "launch_ack":
                    permit_id = payload.get("permit_id")
                    if not claim.permit_id or permit_id != claim.permit_id:
                        _enter_recovery(claim, "unpermitted_launch", "launch_without_valid_permit")
                        deferred_error = Problem(
                            409,
                            "actions_unpermitted_launch",
                            "Launch acknowledgement does not match the issued single-use permit.",
                        )
                    else:
                        claim.permit_consumed_at = now
                        if claim.status == "leased":
                            claim.status = "running"
                            claim.reason = "running"
                        claim.save(update_fields=["permit_consumed_at", "status", "reason"])
                        if job.status == "leased":
                            job.status = "running"
                            job.reason = "running"
                            job.started_at = now
                            job.save(update_fields=["status", "reason", "started_at"])
                        if attempt.status == "leased":
                            attempt.status = "running"
                            attempt.reason = "running"
                            attempt.save(update_fields=["status", "reason"])

                elif kind == "step_start":
                    if claim.permit_consumed_at is None:
                        _enter_recovery(claim, "step_before_permit", "step_start_before_launch_ack")
                        deferred_error = Problem(
                            409,
                            "actions_unpermitted_step",
                            "Step started before permit acknowledgement.",
                        )
                    else:
                        ordinal = int(payload.get("ordinal") or 0)
                        phase = payload.get("phase") or "main"
                        spec = expected_map.get(ordinal) if phase == "main" else None
                        name = (spec["name"] if spec else payload.get("name")) or f"Step {ordinal}"
                        step_id = (spec["id"] if spec else payload.get("step_id")) or ""
                        ActionStep.objects.update_or_create(
                            claim=claim,
                            phase=phase,
                            ordinal=ordinal,
                            defaults={
                                "job": job,
                                "step_id": step_id,
                                "name": name,
                                "expected": spec is not None,
                                "status": "running",
                                "started_at": now,
                            },
                        )

                elif kind == "step_end":
                    if claim.permit_consumed_at is None:
                        _enter_recovery(claim, "step_before_permit", "step_end_before_launch_ack")
                        deferred_error = Problem(
                            409,
                            "actions_unpermitted_step",
                            "Step ended before permit acknowledgement.",
                        )
                    else:
                        ordinal = int(payload.get("ordinal") or 0)
                        phase = payload.get("phase") or "main"
                        spec = expected_map.get(ordinal) if phase == "main" else None
                        exit_code = payload.get("exit_code")
                        signal_num = payload.get("signal_num")
                        cancelled = bool(payload.get("cancelled"))
                        continue_on_error = bool(spec["continue_on_error"]) if spec else False
                        outputs = payload.get("outputs") if isinstance(payload.get("outputs"), dict) else {}

                        if cancelled:
                            outcome = "cancelled"
                            conclusion = "cancelled"
                            step_status = "cancelled"
                        elif exit_code == 0 and signal_num is None:
                            outcome = "success"
                            conclusion = "success"
                            step_status = "completed"
                        else:
                            outcome = "failure"
                            conclusion = "success" if continue_on_error else "failure"
                            step_status = "completed" if continue_on_error else "failed"

                        ActionStep.objects.update_or_create(
                            claim=claim,
                            phase=phase,
                            ordinal=ordinal,
                            defaults={
                                "job": job,
                                "step_id": (spec["id"] if spec else payload.get("step_id")) or "",
                                "name": (spec["name"] if spec else payload.get("name")) or f"Step {ordinal}",
                                "expected": spec is not None,
                                "status": step_status,
                                "outcome": outcome,
                                "conclusion": conclusion,
                                "exit_code": exit_code if isinstance(exit_code, int) else None,
                                "signal_num": signal_num if isinstance(signal_num, int) else None,
                                "outputs": outputs,
                                "finished_at": now,
                            },
                        )
                        log_text = payload.get("log")
                        if isinstance(log_text, str) and log_text:
                            _append_log_chunk(claim, phase=phase, step_ordinal=ordinal, text=log_text)

                elif kind == "step_skip":
                    ordinal = int(payload.get("ordinal") or 0)
                    phase = payload.get("phase") or "main"
                    spec = expected_map.get(ordinal) if phase == "main" else None
                    ActionStep.objects.update_or_create(
                        claim=claim,
                        phase=phase,
                        ordinal=ordinal,
                        defaults={
                            "job": job,
                            "step_id": (spec["id"] if spec else payload.get("step_id")) or "",
                            "name": (spec["name"] if spec else payload.get("name")) or f"Step {ordinal}",
                            "expected": spec is not None,
                            "status": "skipped",
                            "outcome": "skipped",
                            "conclusion": "skipped",
                            "finished_at": now,
                        },
                    )

                elif kind == "cleanup_proof":
                    verified = bool(
                        payload.get("workspace_removed") is True
                        and payload.get("scope_stopped") is True
                        and payload.get("residual_processes") == 0
                    )
                    claim.cleanup_verified = verified
                    claim.cleanup_proof = payload
                    if claim.status in ("leased", "running", "cancelling"):
                        claim.status = "cleaning"
                        claim.reason = "cleanup_verified" if verified else "cleanup_failed"
                    claim.save(update_fields=["cleanup_verified", "cleanup_proof", "status", "reason"])
                    if job.status in ("leased", "running", "cancelling"):
                        job.status = "cleaning"
                        job.reason = claim.reason
                        job.save(update_fields=["status", "reason"])
                    if attempt.status in ("leased", "running", "cancelling"):
                        attempt.status = "cleaning"
                        attempt.reason = claim.reason
                        attempt.save(update_fields=["status", "reason"])
                    if not verified:
                        _enter_recovery(claim, "cleanup_unverified", "cleanup_proof_failed")

                elif kind == "complete":
                    # Only the control plane derives terminal state — never trust supervisor claimed_status!
                    if not claim.cleanup_verified:
                        _enter_recovery(claim, "missing_cleanup_proof", "complete_without_cleanup_proof")
                    else:
                        observed_main = {
                            s.ordinal: s
                            for s in ActionStep.objects.filter(claim=claim, phase="main")
                        }
                        expected_ordinals = [int(x) for x in (job.plan or {}).get("expected_steps") or []]
                        cancelled = bool(job.cancel_requested or claim.status == "cancelling")

                        missing_steps = [
                            ord_num
                            for ord_num in expected_ordinals
                            if ord_num not in observed_main
                            or observed_main[ord_num].status not in ("completed", "failed", "skipped", "cancelled")
                        ]
                        if missing_steps and not cancelled:
                            _enter_recovery(
                                claim,
                                "incomplete_step_sequence",
                                f"missing_expected_steps_{','.join(str(x) for x in missing_steps)}",
                            )
                        else:
                            authority_ok = admission.revalidate_attempt(attempt, allow_active=True)

                            if cancelled or any(s.conclusion == "cancelled" for s in observed_main.values()):
                                final_claim = "cancelled"
                                final_job = "cancelled"
                                final_conclusion = "cancelled"
                                final_reason = "cancelled"
                            elif not authority_ok:
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = attempt.reason or "authority_revoked_during_run"
                            elif any(s.conclusion == "failure" for s in observed_main.values()):
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = "step_failed"
                            else:
                                final_claim = "completed"
                                final_job = "succeeded"
                                final_conclusion = "success"
                                final_reason = "completed"

                            claim.status = final_claim
                            claim.reason = final_reason
                            claim.finished_at = now
                            claim.save(update_fields=["status", "reason", "finished_at"])

                            job.status = final_job
                            job.conclusion = final_conclusion
                            job.reason = final_reason
                            job.finished_at = now
                            if authority_ok:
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
                            attempt.status = final_job
                            attempt.reason = final_reason
                            attempt.save(update_fields=["status", "reason"])

                            if authority_ok and job.published_at is not None:
                                ActionLogChunk.objects.filter(claim=claim, published=False).update(
                                    published=True, expires_at=job.log_expires_at
                                )

                if deferred_error is None:
                    response_payload = {
                        "ok": True,
                        "deduplicated": False,
                        "sequence": sequence,
                        "claim_status": claim.status,
                        "job_status": job.status,
                        "cancel_requested": bool(job.cancel_requested),
                    }

    if deferred_error is not None:
        raise deferred_error
    return response_payload
