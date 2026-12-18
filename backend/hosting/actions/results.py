"""Exclusive owner of ActionStep, ActionObservation, ActionLogChunk, and terminal result derivation.

Only the control plane derives terminal job and attempt status after verifying
permit consumption, ordered irreversible step lifecycle evidence, independently
validated skips, verified cleanup proof, and revalidated authorization. Raw log
text is stored only in expirable ActionLogChunk rows, never duplicated in
immutable ActionObservation payloads.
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
    ActionJobOutput,
    ActionLogChunk,
    ActionObservation,
    ActionStep,
    JobAttempt,
)
from . import admission, concurrency, deployment_requests, deployments, environments, expressions, graph, grants, validator, workers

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


def _redacted_observation_payload(payload):
    """Keep raw logs and job outputs out of immutable ActionObservation rows; keep their digests.

    Logs live in expirable ActionLogChunk rows and outputs in ActionJobOutput.
    """
    stored = payload
    if isinstance(payload.get("log"), str):
        stored = {k: v for k, v in stored.items() if k != "log"}
        raw = payload["log"].encode("utf-8")
        stored["log_sha256"] = validator.sha256_bytes(raw)
        stored["log_bytes"] = len(raw)
    if "job_outputs" in payload:
        stored = {k: v for k, v in stored.items() if k != "job_outputs"}
        stored["job_outputs_sha256"] = validator.sha256_bytes(
            validator.canonical_json(payload["job_outputs"]).encode("utf-8")
        )
    return stored


def accept_job_outputs(job, raw):
    """Validate supervisor-reported job outputs against the job's declared output names.

    Returns (outputs, dropped): undeclared names, non-string values and values past the size bound
    are dropped rather than trusted.
    """
    declared = set(((job.plan or {}).get("job_outputs") or {}).keys())
    outputs = {}
    dropped = []
    budget = graph.MAX_JOB_OUTPUT_BYTES
    if not isinstance(raw, dict):
        return outputs, (["<malformed>"] if raw is not None else [])
    for name in sorted(raw):
        value = raw[name]
        if not isinstance(name, str) or name not in declared or not isinstance(value, str):
            dropped.append(str(name)[:128])
            continue
        size = len(name.encode("utf-8")) + len(value.encode("utf-8"))
        if size > budget:
            dropped.append(name)
            continue
        budget -= size
        outputs[name] = value
    return outputs, dropped[:256]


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
    """Idempotently transition active claim/job/attempt to recovery_required and quarantine resource."""
    grants.revoke_claim_grants(claim, reason)
    now = timezone.now()
    if claim.status not in ("recovery_required", "completed", "failed", "cancelled", "fenced"):
        claim.status = "recovery_required"
        claim.reason = reason
        claim.save(update_fields=["status", "reason"])
    job = claim.job
    if job.status not in ("recovery_required", "succeeded", "failed", "cancelled", "skipped"):
        job.status = "recovery_required"
        job.reason = reason
        job.save(update_fields=["status", "reason"])
    graph.refresh_attempt(job.attempt)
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


# The executor's github context also carries gateway URLs and the job token, which the control
# plane cannot reproduce. A condition that reads them, or the github object as a whole, cannot be
# re-evaluated here, so the supervisor's skip is accepted for it.
_KNOWN_GITHUB_KEYS = frozenset(
    ("event_name", "sha", "ref", "repository", "workflow", "job", "run_id", "run_number",
     "run_attempt", "actor", "repository_owner", "event", "head_ref", "base_ref", "ref_name",
     "ref_type", "event_path", "action", "workspace", "triggering_actor")
)
_GITHUB_REF_RE = re.compile(r"\bgithub\b(\s*\.\s*([A-Za-z_][A-Za-z0-9_-]*))?", re.IGNORECASE)


def _reads_unknown_github(expr):
    for match in _GITHUB_REF_RE.finditer(expr):
        key = match.group(2)
        if key is None or key.lower() not in _KNOWN_GITHUB_KEYS:
            return True
    return False


def _can_skip_step(job, spec, prior_steps, cancelled):
    """Return True only when the control plane independently confirms a step may be skipped.

    The condition is re-evaluated with the same expression port the executor uses. Contexts the
    control plane does not hold (env, unknown github fields) make the condition undecidable here,
    and an undecidable condition accepts the skip rather than failing a correct job.
    """
    failed = any(s.conclusion == "failure" for s in prior_steps)
    if_expr = spec.get("if_expr")
    if if_expr is None or not str(if_expr).strip():
        # An unconditional step may only be skipped after a failure or a cancellation.
        return failed or cancelled
    if isinstance(if_expr, bool):
        return not if_expr
    raw = str(if_expr)
    if _reads_unknown_github(raw):
        return True
    plan = job.plan or {}
    github = {
        **(plan.get("github") or {}),
        "event_name": plan.get("event_name") or "workflow_dispatch",
        "sha": plan.get("source_commit") or "",
        "ref": plan.get("event_ref") or "",
        "repository": plan.get("repository") or "",
        "workflow": plan.get("workflow_name") or plan.get("workflow_path") or "",
        "job": plan.get("job_id") or "",
    }
    steps_ctx = {}
    for s in prior_steps:
        if s.step_id:
            steps_ctx[s.step_id] = {
                "outcome": s.outcome,
                "conclusion": s.conclusion,
                "outputs": s.outputs or {},
            }
    contexts = {
        "inputs": plan.get("inputs") or {},
        "github": github,
        "runner": {"os": "Linux", "arch": "X64"},
        "matrix": plan.get("matrix") or {},
        "needs": plan.get("needs") or {},
        "strategy": plan.get("strategy") or {},
        "vars": environments.job_vars(job),
        "steps": steps_ctx,
        "job": {"status": "cancelled" if cancelled else ("failure" if failed else "success")},
    }
    functions = {
        "success": lambda: not cancelled and not failed,
        "failure": lambda: not cancelled and failed,
        "cancelled": lambda: bool(cancelled),
        "always": lambda: True,
    }
    port = expressions.module()
    try:
        return not port.evaluate_condition(raw, contexts, functions)
    except port.ExpressionError:
        return True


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
    stored_payload = _redacted_observation_payload(payload)

    deferred_error = None
    response_payload = None
    job_finished = False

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
                    payload=stored_payload,
                )
                claim.last_sequence = sequence
                claim.heartbeat_at = now
                next_lease = now + timedelta(seconds=workers.LEASE_SECONDS)
                if claim.job_deadline_at is not None:
                    hard_stop = claim.job_deadline_at + timedelta(
                        seconds=claim.pool.cleanup_timeout_seconds
                    )
                    next_lease = min(next_lease, hard_stop)
                claim.lease_expires_at = next_lease
                claim.save(update_fields=["last_sequence", "heartbeat_at", "lease_expires_at"])

                job = claim.job
                attempt = job.attempt
                expected_map = _expected_step_map(job)
                expected_ordinals = sorted(expected_map)

                if kind == "launch_ack":
                    permit_id = payload.get("permit_id")
                    if not claim.permit_id or permit_id != claim.permit_id or claim.permit_consumed_at is not None:
                        _enter_recovery(claim, "unpermitted_launch", "launch_without_valid_permit")
                        deferred_error = Problem(
                            409,
                            "actions_unpermitted_launch",
                            "Launch acknowledgement does not match an unconsumed single-use permit.",
                        )
                    else:
                        limits = (job.plan or {}).get("limits") or {}
                        job_sec = int(limits.get("job_timeout_seconds") or claim.pool.job_timeout_seconds)
                        run_sec = int(limits.get("run_timeout_seconds") or claim.pool.run_timeout_seconds)
                        job_dl = min(
                            now + timedelta(seconds=job_sec),
                            concurrency.run_started_at(attempt) + timedelta(seconds=run_sec),
                        )
                        claim.permit_consumed_at = now
                        claim.job_deadline_at = job_dl
                        if claim.status == "leased":
                            claim.status = "running"
                            claim.reason = "running"
                        claim.save(
                            update_fields=["permit_consumed_at", "job_deadline_at", "status", "reason"]
                        )
                        if job.status == "leased":
                            job.status = "running"
                            job.reason = "running"
                            job.started_at = now
                            job.save(update_fields=["status", "reason", "started_at"])
                        graph.refresh_attempt(attempt)

                elif kind == "step_start":
                    ordinal = int(payload.get("ordinal") or 0)
                    phase = payload.get("phase") or "main"
                    if phase not in ("setup", "main", "post"):
                        raise invalid(f"Unsupported step phase {phase!r}.")
                    spec = expected_map.get(ordinal) if phase == "main" else None
                    existing_step = ActionStep.objects.filter(
                        claim=claim, phase=phase, ordinal=ordinal
                    ).first()
                    prior_ok = all(
                        ActionStep.objects.filter(
                            claim=claim,
                            phase="main",
                            ordinal=p,
                            status__in=("completed", "failed", "skipped", "cancelled"),
                        ).exists()
                        for p in expected_ordinals
                        if p < ordinal
                    )
                    if claim.permit_consumed_at is None:
                        _enter_recovery(claim, "step_before_permit", "step_start_before_launch_ack")
                        deferred_error = Problem(
                            409, "actions_unpermitted_step", "Step started before permit acknowledgement."
                        )
                    elif existing_step is not None or (phase == "main" and (spec is None or not prior_ok)):
                        _enter_recovery(claim, "invalid_step_order", f"invalid_step_start_{ordinal}")
                        deferred_error = Problem(
                            409, "actions_invalid_step_order", "Step start violates expected step order or duplicates a step."
                        )
                    else:
                        ActionStep.objects.create(
                            job=job,
                            claim=claim,
                            phase=phase,
                            ordinal=ordinal,
                            step_id=(spec["id"] if spec else payload.get("step_id")) or "",
                            name=(spec["name"] if spec else payload.get("name")) or f"Step {ordinal}",
                            expected=spec is not None,
                            status="running",
                            started_at=now,
                        )

                elif kind == "step_end":
                    ordinal = int(payload.get("ordinal") or 0)
                    phase = payload.get("phase") or "main"
                    if phase not in ("setup", "main", "post"):
                        raise invalid(f"Unsupported step phase {phase!r}.")
                    spec = expected_map.get(ordinal) if phase == "main" else None
                    step = ActionStep.objects.filter(
                        claim=claim, phase=phase, ordinal=ordinal
                    ).first()
                    if claim.permit_consumed_at is None:
                        _enter_recovery(claim, "step_before_permit", "step_end_before_launch_ack")
                        deferred_error = Problem(
                            409, "actions_unpermitted_step", "Step ended before permit acknowledgement."
                        )
                    elif step is None or step.status != "running":
                        _enter_recovery(claim, "unmatched_step_end", f"unmatched_step_end_{ordinal}")
                        deferred_error = Problem(
                            409,
                            "actions_unmatched_step_end",
                            "Step end requires a matching active step_start and cannot overwrite completed steps.",
                        )
                    else:
                        exit_code = payload.get("exit_code")
                        signal_num = payload.get("signal_num")
                        cancelled = bool(payload.get("cancelled"))
                        planned = spec["continue_on_error"] if spec else False
                        # An expression is evaluated by the supervisor, which has the step contexts;
                        # a literal stays authoritative here.
                        continue_on_error = (
                            payload.get("continue_on_error") is True
                            if isinstance(planned, str)
                            else bool(planned)
                        )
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

                        step.status = step_status
                        step.outcome = outcome
                        step.conclusion = conclusion
                        step.exit_code = exit_code if isinstance(exit_code, int) else None
                        step.signal_num = signal_num if isinstance(signal_num, int) else None
                        step.outputs = outputs
                        step.finished_at = now
                        step.save(
                            update_fields=[
                                "status",
                                "outcome",
                                "conclusion",
                                "exit_code",
                                "signal_num",
                                "outputs",
                                "finished_at",
                            ]
                        )
                        log_text = payload.get("log")
                        if isinstance(log_text, str) and log_text:
                            _append_log_chunk(claim, phase=phase, step_ordinal=ordinal, text=log_text)

                elif kind == "step_skip":
                    ordinal = int(payload.get("ordinal") or 0)
                    phase = payload.get("phase") or "main"
                    if phase not in ("setup", "main", "post"):
                        raise invalid(f"Unsupported step phase {phase!r}.")
                    spec = expected_map.get(ordinal) if phase == "main" else None
                    existing_step = ActionStep.objects.filter(
                        claim=claim, phase=phase, ordinal=ordinal
                    ).first()
                    prior_steps = list(
                        ActionStep.objects.filter(claim=claim, phase="main", ordinal__lt=ordinal).order_by(
                            "ordinal"
                        )
                    )
                    prior_ok = len(prior_steps) == sum(1 for p in expected_ordinals if p < ordinal) and all(
                        s.status in ("completed", "failed", "skipped", "cancelled") for s in prior_steps
                    )
                    timed_out = (
                        claim.job_deadline_at is not None and now >= claim.job_deadline_at
                    )
                    cancelled = bool(job.cancel_requested or claim.status == "cancelling" or timed_out)

                    if claim.permit_consumed_at is None:
                        _enter_recovery(claim, "step_before_permit", "step_skip_before_launch_ack")
                        deferred_error = Problem(
                            409, "actions_unpermitted_step", "Step skip requires an acknowledged launch permit."
                        )
                    elif existing_step is not None or (phase == "main" and (spec is None or not prior_ok)):
                        _enter_recovery(claim, "invalid_step_order", f"invalid_step_skip_{ordinal}")
                        deferred_error = Problem(
                            409, "actions_invalid_step_order", "Step skip violates expected order or duplicates a step."
                        )
                    elif phase == "main" and not _can_skip_step(job, spec, prior_steps, cancelled):
                        _enter_recovery(claim, "invalid_step_skip", f"unjustified_step_skip_{ordinal}")
                        deferred_error = Problem(
                            409,
                            "actions_invalid_step_skip",
                            "Unconditional step cannot be skipped without prior failure or cancellation.",
                        )
                    else:
                        ActionStep.objects.create(
                            job=job,
                            claim=claim,
                            phase=phase,
                            ordinal=ordinal,
                            step_id=(spec["id"] if spec else payload.get("step_id")) or "",
                            name=(spec["name"] if spec else payload.get("name")) or f"Step {ordinal}",
                            expected=spec is not None,
                            status="skipped",
                            outcome="skipped",
                            conclusion="skipped",
                            finished_at=now,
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
                        # A group cancellation's reason must survive until completion reports it.
                        if job.reason not in graph.CONCURRENCY_CANCEL_REASONS:
                            job.reason = claim.reason
                        job.save(update_fields=["status", "reason"])
                    graph.refresh_attempt(attempt)
                    if not verified:
                        _enter_recovery(claim, "cleanup_unverified", "cleanup_proof_failed")

                elif kind == "complete":
                    # Only the control plane derives terminal state — never trust supervisor claimed_status!
                    timed_out = bool(
                        job.reason == "job_timeout"
                        or claim.reason == "job_timeout"
                        or (claim.job_deadline_at is not None and now >= claim.job_deadline_at)
                    )
                    cancelled = bool(job.cancel_requested or claim.status == "cancelling")
                    if not claim.cleanup_verified:
                        _enter_recovery(claim, "missing_cleanup_proof", "complete_without_cleanup_proof")
                    elif claim.permit_consumed_at is None and not cancelled:
                        _enter_recovery(claim, "unpermitted_completion", "complete_without_permit")
                    else:
                        observed_main = {
                            s.ordinal: s
                            for s in ActionStep.objects.filter(claim=claim, phase="main")
                        }
                        missing_or_unverified = [
                            ord_num
                            for ord_num in expected_ordinals
                            if ord_num not in observed_main
                            or observed_main[ord_num].status
                            not in ("completed", "failed", "skipped", "cancelled")
                            or (
                                observed_main[ord_num].status != "skipped"
                                and (
                                    observed_main[ord_num].started_at is None
                                    or observed_main[ord_num].finished_at is None
                                )
                            )
                        ]
                        if missing_or_unverified and not (cancelled or timed_out):
                            _enter_recovery(
                                claim,
                                "incomplete_step_sequence",
                                f"missing_expected_steps_{','.join(str(x) for x in missing_or_unverified)}",
                            )
                        else:
                            authority_ok = admission.revalidate_attempt(attempt, allow_active=True)

                            observed_post = list(ActionStep.objects.filter(claim=claim, phase="post"))
                            if timed_out and job.reason != "cancel_requested":
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = "job_timeout"
                            elif cancelled or any(
                                s.conclusion == "cancelled" for s in observed_main.values()
                            ):
                                final_claim = "cancelled"
                                final_job = "cancelled"
                                final_conclusion = "cancelled"
                                final_reason = (
                                    job.reason if job.reason in graph.CONCURRENCY_CANCEL_REASONS else "cancelled"
                                )
                            elif not authority_ok:
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = attempt.reason or "authority_revoked_during_run"
                            elif claim.compat_failures.exists():
                                # A step may catch an unsupported or denied compatibility call and exit 0;
                                # the job still depended on behavior this platform does not provide.
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = "compat_unsupported"
                            elif any(
                                s.conclusion == "failure" for s in observed_main.values()
                            ) or any(s.conclusion == "failure" for s in observed_post):
                                final_claim = "failed"
                                final_job = "failed"
                                final_conclusion = "failure"
                                final_reason = (
                                    "post_step_failed"
                                    if any(s.conclusion == "failure" for s in observed_post)
                                    and not any(s.conclusion == "failure" for s in observed_main.values())
                                    else "step_failed"
                                )
                            else:
                                final_claim = "completed"
                                final_job = "succeeded"
                                final_conclusion = "success"
                                final_reason = "completed"

                            grants.revoke_claim_grants(claim, final_reason)

                            claim.status = final_claim
                            claim.reason = final_reason
                            claim.finished_at = now
                            claim.save(update_fields=["status", "reason", "finished_at"])

                            # The URL is stored before the final status, which closes it.
                            if authority_ok and final_job in ("succeeded", "failed"):
                                deployments.record_url(job, payload.get("environment_url"))
                            # The receiver request is part of the success: written before it, in
                            # the same transaction, or SQL refuses the job's final status.
                            if final_job == "succeeded":
                                deployment_requests.intend(job, now)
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
                            # A job whose authority lapsed publishes nothing, outputs included.
                            outputs, dropped = accept_job_outputs(job, payload.get("job_outputs"))
                            if authority_ok and (job.plan.get("job_outputs") or dropped):
                                ActionJobOutput.objects.create(job=job, outputs=outputs, dropped=dropped)
                            graph.fail_fast(job, now)
                            graph.refresh_attempt(attempt)
                            job_finished = True

                            if authority_ok and job.published_at is not None:
                                ActionLogChunk.objects.filter(claim=claim, published=False).update(
                                    published=True, expires_at=job.log_expires_at
                                )

                if deferred_error is None:
                    obs_timed_out = bool(
                        claim.job_deadline_at is not None and now >= claim.job_deadline_at
                    )
                    response_payload = {
                        "ok": True,
                        "deduplicated": False,
                        "sequence": sequence,
                        "claim_status": claim.status,
                        "job_status": job.status,
                        "cancel_requested": bool(job.cancel_requested or obs_timed_out),
                        "timed_out": obs_timed_out,
                    }

    if job_finished:
        # Dependent jobs are created after the commit, so a slow evaluator never holds this write.
        graph.advance_quietly(attempt.pk)
    if deferred_error is not None:
        raise deferred_error
    return response_payload
