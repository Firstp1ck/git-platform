"""Job graph of an ActionAttempt: templates, readiness, gating, and the derived attempt status.

Dispatch stores every job of the workflow as an immutable template in `ActionAttemptGraph`.
`advance` creates `ActionJob` rows for templates whose `needs` have all settled: it evaluates the
job's `if:`, matrix, `fail-fast`, `max-parallel` and `continue-on-error` with the pinned upstream
expression package (`tests/actions/validation/evaluate.mjs`), then inserts one waiting row per
matrix cell, or one skipped or failed row. `refresh_attempt` is the only writer of an attempt's
status once it has a graph: it derives the status from all job rows.

The Node evaluator runs between two transactions, so callers must invoke `advance` outside any
transaction: request handlers call it after their write commits.
"""

import json
import subprocess
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from ..errors import Problem, Unavailable
from ..models import ActionAttemptGraph, ActionJob, ActionJobOutput, ActionPool, JobAttempt
from . import concurrency, grants, validator

REPO_ROOT = Path(__file__).resolve().parents[3]
EVALUATOR_SCRIPT = REPO_ROOT / "tests" / "actions" / "validation" / "evaluate.mjs"
EVALUATOR_TIMEOUT_SECONDS = 10.0
EVALUATOR_MAX_STDOUT = 8 * 1024 * 1024
# evaluate.mjs refuses input past 4 MiB; requests are encoded exactly as run_evaluator sends them.
EVALUATOR_MAX_INPUT = 4 * 1024 * 1024 - 1024

MAX_GRAPH_TEMPLATES = 256
MAX_GRAPH_JOBS = 512
MAX_MATRIX_CELLS = 256
MAX_JOB_OUTPUT_BYTES = 1024 * 1024
MAX_MATRIX_KEY = 128
# One dependent's `needs` context, and the needs contexts of one evaluator request, stay well under
# evaluate.mjs's 4 MiB input bound; an oversized needs context fails the job instead of retrying.
MAX_NEEDS_CONTEXT_BYTES = 1024 * 1024
MAX_GATE_NEEDS_BYTES = 3 * 1024 * 1024
# The workflow-level `concurrency:` spec rides in the graph contexts under this key; it is not an
# expression context and never reaches the evaluator as one.
WORKFLOW_CONCURRENCY_KEY = "_workflow_concurrency"
# Reasons a run or job is cancelled for its group; cleanup and completion keep them instead of
# the generic "cancelled", so the run reports why it stopped.
CONCURRENCY_CANCEL_REASONS = frozenset(
    ("concurrency_cancelled", "concurrency_replaced", "concurrency_queue_full", "concurrency_wait_timeout")
)

ACTIVE_ATTEMPT = ("waiting", "leased", "running", "cleaning", "cancelling")
ACTIVE_JOB = ("leased", "running", "cleaning", "cancelling")
TERMINAL_JOB = ("succeeded", "failed", "cancelled", "skipped")
TERMINAL_ATTEMPT = ("succeeded", "failed", "cancelled", "invalidated", "rejected")


# --------------------------------------------------------------------------- evaluator


def _evaluator_command():
    node_bin, _ = validator._validator_command()
    script = Path(getattr(settings, "ACTIONS_EVALUATOR_SCRIPT", EVALUATOR_SCRIPT))
    if not script.is_file():
        raise Unavailable("Actions expression evaluator")
    return node_bin, str(script)


def encoded_size(request):
    return len(json.dumps(request, separators=(",", ":")).encode("utf-8"))


def run_evaluator(request):
    """Run evaluate.mjs on one JSON request and return its parsed result.

    Raises Unavailable when Node is missing, times out, overflows its output bound, or rejects the
    request; a rejected request is a control-plane bug, never a workflow error.
    """
    node_bin, script = _evaluator_command()
    body = json.dumps(request, separators=(",", ":")).encode("utf-8")
    if len(body) > EVALUATOR_MAX_INPUT:
        # Callers size requests with fit_request; reaching this is a control-plane bug.
        raise Unavailable("Actions expression evaluator request exceeded its bound")
    try:
        done = subprocess.run(
            [node_bin, script],
            input=body,
            capture_output=True,
            timeout=EVALUATOR_TIMEOUT_SECONDS,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
        )
    except subprocess.TimeoutExpired:
        raise Unavailable("Actions expression evaluator timed out") from None
    if len(done.stdout) > EVALUATOR_MAX_STDOUT:
        raise Unavailable("Actions expression evaluator output exceeded its bound")
    try:
        report = json.loads(done.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Unavailable("Actions expression evaluator returned malformed output") from None
    if done.returncode != 0 or not isinstance(report, dict) or "error" in report:
        raise Unavailable("Actions expression evaluator rejected the request")
    return report


# --------------------------------------------------------------------------- templates


def github_context(*, run, attempt, plan, repo):
    """The `github` context the control plane and the supervisor share for one attempt."""
    return {
        "event_name": plan.get("event_name") or run.event_name,
        "event": {"inputs": dict(attempt.inputs or {})} if run.event_name == "workflow_dispatch" else {},
        "ref": plan.get("event_ref") or "",
        "sha": run.source_commit,
        "repository": f"{repo.owner.username}/{repo.name}",
        "repository_owner": repo.owner.username,
        "workflow": plan.get("workflow_name") or run.path,
        "workflow_ref": run.path,
        "run_id": str(run.pk),
        "run_number": str(run.number),
        "run_attempt": str(attempt.attempt_number),
        "actor": attempt.actor.username,
        "triggering_actor": attempt.actor.username,
    }


def build_templates(validated, build_plan):
    """Return {job_id: template} for every job of a validated workflow.

    `build_plan(job_plan)` returns (pool, runner_label, plan) for one job and raises Problem when the
    job cannot run here. Templates keep the expressions unevaluated.
    """
    job_plans = validated.get("job_plans") or []
    if not job_plans:
        raise Problem(400, "actions_no_jobs", "Workflow has no executable jobs.")
    if len(job_plans) > MAX_GRAPH_TEMPLATES:
        raise Problem(
            400,
            "actions_graph_too_large",
            f"Workflow declares more than {MAX_GRAPH_TEMPLATES} jobs.",
        )
    ids = {jp["id"] for jp in job_plans}
    templates = {}
    for jp in job_plans:
        needs = list(jp.get("needs") or [])
        unknown = [n for n in needs if n not in ids]
        if unknown:
            raise Problem(400, "actions_needs_unknown", f"Job {jp['id']!r} needs an undefined job.")
        pool, runner_label, plan = build_plan(jp)
        templates[jp["id"]] = {
            "name": jp.get("name") or jp["id"],
            "needs": needs,
            "if_expr": jp.get("if_expr"),
            "strategy": jp.get("strategy"),
            "continue_on_error": jp.get("continue_on_error"),
            "outputs": dict(jp.get("outputs") or {}),
            "concurrency": jp.get("concurrency"),
            "pool_id": pool.pk,
            "pool_policy_revision": pool.policy_revision,
            "runner_label": runner_label,
            "plan": plan,
        }
    return templates


def create_graph(attempt, templates, contexts):
    return ActionAttemptGraph.objects.create(
        attempt=attempt,
        templates=templates,
        contexts=contexts,
        max_jobs=MAX_GRAPH_JOBS,
    )


# --------------------------------------------------------------------------- needs context


def job_result(rows):
    """Aggregate one job's rows into the `needs.<id>.result` value.

    A failed cell with continue-on-error counts as success, so dependents still run.
    """
    if not rows:
        return "skipped"
    conclusions = []
    for row in rows:
        c = row.conclusion or ""
        if c == "failure" and (row.plan or {}).get("continue_on_error"):
            c = "success"
        conclusions.append(c)
    if "failure" in conclusions:
        return "failure"
    if "cancelled" in conclusions:
        return "cancelled"
    if all(c == "skipped" for c in conclusions):
        return "skipped"
    return "success"


def job_outputs(rows, outputs_by_job):
    """Merge matrix cell outputs: later-finishing cells win, empty values never overwrite."""
    merged = {}
    ordered = sorted(rows, key=lambda r: (r.finished_at or r.created_at, r.pk))
    for row in ordered:
        for name, value in (outputs_by_job.get(row.pk) or {}).items():
            if value != "" or name not in merged:
                merged[name] = value
    return merged


def _settled(template_id, rows_by_template):
    rows = rows_by_template.get(template_id)
    return bool(rows) and all(r.status in TERMINAL_JOB for r in rows)


def _ready(graph, rows_by_template):
    ready = []
    for job_id, tpl in graph.templates.items():
        if job_id in rows_by_template:
            continue
        if all(_settled(n, rows_by_template) for n in tpl["needs"]):
            ready.append(job_id)
    return ready


def _needs_context(names, rows_by_template, outputs_by_job):
    return {
        n: {
            "result": job_result(rows_by_template.get(n, [])),
            "outputs": job_outputs(rows_by_template.get(n, []), outputs_by_job),
        }
        for n in names
    }


def _load(attempt_id):
    graph = (
        ActionAttemptGraph.objects.select_related("attempt", "attempt__run", "attempt__repo")
        .filter(attempt_id=attempt_id)
        .first()
    )
    if graph is None:
        return None, []
    rows = list(ActionJob.objects.filter(attempt_id=attempt_id).order_by("id"))
    return graph, rows


def _group(rows):
    grouped = {}
    for row in rows:
        grouped.setdefault(row.job_id, []).append(row)
    return grouped


def _outputs_for(rows):
    return {
        o.job_id: o.outputs
        for o in ActionJobOutput.objects.filter(job_id__in=[r.pk for r in rows])
    }


def _producer_sizes(names, rows_by_template, outputs_by_job):
    ctx = _needs_context(names, rows_by_template, outputs_by_job)
    return {n: len(validator.canonical_json(ctx[n]).encode("utf-8")) for n in names}


def plan_batch(graph, rows_by_template, ready, outputs_by_job):
    """Split ready templates into (batch, oversized) for one evaluator request.

    `oversized` jobs have a needs context past MAX_NEEDS_CONTEXT_BYTES and fail without evaluation.
    `batch` takes ready jobs in order while the union of their needs contexts fits
    MAX_GATE_NEEDS_BYTES; the rest wait for the next round of `advance`.
    """
    templates = graph.templates
    needed = sorted({n for job_id in ready for n in templates[job_id]["needs"]})
    sizes = _producer_sizes(needed, rows_by_template, outputs_by_job)
    batch, oversized, union = [], [], set()
    for job_id in ready:
        needs = set(templates[job_id]["needs"])
        if sum(sizes[n] for n in needs) > MAX_NEEDS_CONTEXT_BYTES:
            oversized.append(job_id)
            continue
        if batch and sum(sizes[n] for n in union | needs) > MAX_GATE_NEEDS_BYTES:
            continue
        batch.append(job_id)
        union |= needs
    return batch, oversized


def fit_request(graph, rows_by_template, batch, outputs_by_job, *, workflow_concurrency=None):
    """Build the gate request for `batch`, dropping jobs from its end until it fits the
    evaluator's input bound. Returns (request or None, batch, too_large).

    `too_large` names a job whose request exceeds the bound on its own (its strategy, plus the
    shared contexts, is too big); it fails instead of being retried forever. With
    `workflow_concurrency`, a request is built even for an empty batch so the group is evaluated.
    """
    batch = list(batch)
    too_large = []
    while batch or workflow_concurrency is not None:
        request = gate_request(
            graph, rows_by_template, batch, outputs_by_job, workflow_concurrency=workflow_concurrency
        )
        if encoded_size(request) <= EVALUATOR_MAX_INPUT:
            return request, batch, too_large
        if not batch:
            break
        if len(batch) == 1:
            too_large.append(batch.pop())
        else:
            batch.pop()
    return None, batch, too_large


def gate_request(graph, rows_by_template, ready, outputs_by_job, *, workflow_concurrency=None):
    templates = graph.templates
    needed = sorted({n for job_id in ready for n in templates[job_id]["needs"]})
    contexts = {k: v for k, v in graph.contexts.items() if k != WORKFLOW_CONCURRENCY_KEY}
    contexts["needs"] = _needs_context(needed, rows_by_template, outputs_by_job)
    request = {
        "mode": "gate",
        "jobs": [
            {
                "id": job_id,
                "needs": templates[job_id]["needs"],
                "if_expr": templates[job_id]["if_expr"],
                "strategy": templates[job_id]["strategy"],
                "continue_on_error": templates[job_id]["continue_on_error"],
                "concurrency": templates[job_id].get("concurrency"),
            }
            for job_id in ready
        ],
        "contexts": contexts,
        "needs_map": {job_id: tpl["needs"] for job_id, tpl in templates.items()},
        "results": {job_id: job_result(rows) for job_id, rows in rows_by_template.items()},
        "cancelled": graph.cancel_requested_at is not None,
        "limits": {"max_matrix": MAX_MATRIX_CELLS},
    }
    if workflow_concurrency is not None:
        request["workflow_concurrency"] = workflow_concurrency
    return request


# --------------------------------------------------------------------------- materialization


def matrix_key(index, matrix):
    if matrix is None:
        return ""
    key = f"{index:03d}:{validator.canonical_json(matrix)}"
    if len(key) > MAX_MATRIX_KEY:
        key = f"{index:03d}:sha256:{validator.sha256_bytes(key.encode('utf-8'))}"
    return key


def _display_name(name, matrix):
    if not matrix:
        return name
    parts = []
    for value in matrix.values():
        if isinstance(value, bool):
            parts.append("true" if value else "false")
        elif value is None:
            parts.append("")
        elif isinstance(value, (dict, list)):
            parts.append(json.dumps(value, separators=(",", ":")))
        else:
            parts.append(str(value))
    return f"{name} ({', '.join(parts)})"[:200]


def _insert(attempt, tpl, job_id, key, plan, pool, *, status="waiting", conclusion="", reason="queued", now=None):
    digest = validator.sha256_bytes(validator.canonical_json(plan).encode("utf-8"))
    fields = {}
    if status == "skipped":
        fields["finished_at"] = now
    return ActionJob.objects.create(
        attempt=attempt,
        repo=attempt.repo,
        pool=pool,
        pool_policy_revision=pool.policy_revision,
        call_path=".",
        job_id=job_id,
        matrix_key=key,
        runner_label=tpl["runner_label"],
        job_digest=digest,
        plan=plan,
        status=status,
        conclusion=conclusion,
        reason=reason,
        **fields,
    )


def _finish(job, status, conclusion, reason, now, *, cancel=False):
    fields = ["status", "conclusion", "reason", "finished_at", "published_at", "log_expires_at"]
    if cancel:
        job.cancel_requested = True
        fields.append("cancel_requested")
    job.status = status
    job.conclusion = conclusion
    job.reason = reason
    job.finished_at = now
    job.published_at = now
    job.log_expires_at = now + timedelta(days=settings.ACTIONS_LOG_DAYS)
    job.save(update_fields=fields)


def finish_waiting(job, status, conclusion, reason, now):
    """End a waiting, never-claimed job with a terminal status (its logs publish empty)."""
    _finish(job, status, conclusion, reason, now)


def _materialize(graph, rows_by_template, ready, report, outputs_by_job):
    """Insert job rows for evaluated templates. Returns the number of templates materialized."""
    attempt = graph.attempt
    now = timezone.now()
    total = sum(len(rows) for rows in rows_by_template.values())
    # Every template needs at least one row, so a matrix may only expand into the space left after
    # one row is reserved for each template that has none yet.
    unrowed = sum(1 for job_id in graph.templates if job_id not in rows_by_template)
    results = (report or {}).get("jobs") or {}
    made = 0
    for job_id in ready:
        unrowed -= 1
        tpl = graph.templates[job_id]
        result = results.get(job_id)
        pool = ActionPool.objects.filter(pk=tpl["pool_id"]).first()
        if pool is None:
            raise Unavailable("Actions pool for a graph template is missing")
        needs_ctx = _needs_context(tpl["needs"], rows_by_template, outputs_by_job)
        base = {
            **tpl["plan"],
            "needs": needs_ctx,
            "job_outputs": tpl["outputs"],
            "github": graph.contexts.get("github") or {},
        }
        error = None
        if not isinstance(result, dict):
            error = {"code": "graph_evaluation_missing", "reason": "The evaluator returned no result for this job."}
        elif result.get("error"):
            error = {
                "code": str(result["error"].get("code") or "expression_error")[:64],
                "reason": str(result["error"].get("reason") or "")[:500],
            }
        elif result.get("run") and total + len(result.get("cells") or []) + unrowed > graph.max_jobs:
            error = {"code": "graph_too_large", "reason": f"The run would exceed {graph.max_jobs} jobs."}

        if error is not None:
            plan = {**base, "graph_error": error}
            row = _insert(attempt, tpl, job_id, "", plan, pool)
            _finish(row, "failed", "failure", error["code"], now)
            total += 1
        elif not result.get("run"):
            plan = {**base, "skip_reason": result.get("skip_reason") or "condition_false"}
            _insert(
                attempt, tpl, job_id, "", plan, pool,
                status="skipped", conclusion="skipped",
                reason=plan["skip_reason"], now=now,
            )
            total += 1
        else:
            stale_pool = (
                not pool.enabled or pool.policy_revision != tpl["pool_policy_revision"]
            )
            for index, cell in enumerate(result.get("cells") or []):
                matrix = cell.get("matrix")
                plan = {
                    **base,
                    "job_name": _display_name(tpl["name"], matrix),
                    "matrix": matrix or {},
                    "strategy": cell.get("strategy") or {},
                    "continue_on_error": bool(cell.get("continue_on_error")),
                    "fail_fast": bool(result.get("fail_fast", True)),
                    "max_parallel": result.get("max_parallel"),
                }
                spec = cell.get("concurrency")
                if spec:
                    plan["concurrency"] = spec
                row = _insert(attempt, tpl, job_id, matrix_key(index, matrix), plan, pool)
                if stale_pool:
                    _finish(row, "cancelled", "cancelled", "pool_policy_changed", now)
                elif spec and concurrency.holds_group(attempt, spec):
                    # The job would wait forever for a group its own run holds.
                    _finish(row, "cancelled", "cancelled", "concurrency_deadlock", now)
                elif spec:
                    slot = concurrency.reserve(attempt, row, spec, now)
                    if slot.status == "cancelled":
                        _finish(row, "cancelled", "cancelled", slot.reason, now)
                total += 1
        made += 1
    return made


def finish_unstarted(graph, now, status, conclusion, reason, *, error=None):
    """End every template that has no job row yet with one terminal row.

    Used when the run cannot start at all: its workflow group was replaced, timed out, refused or
    invalid, or the run was cancelled while it waited for the group.
    """
    attempt = graph.attempt
    existing = set(ActionJob.objects.filter(attempt=attempt).values_list("job_id", flat=True))
    for job_id, tpl in graph.templates.items():
        if job_id in existing:
            continue
        pool = ActionPool.objects.filter(pk=tpl["pool_id"]).first()
        if pool is None:
            raise Unavailable("Actions pool for a graph template is missing")
        plan = {
            **tpl["plan"],
            "needs": {},
            "job_outputs": tpl["outputs"],
            "github": graph.contexts.get("github") or {},
        }
        if error is not None:
            plan["graph_error"] = error
        row = _insert(attempt, tpl, job_id, "", plan, pool)
        _finish(row, status, conclusion, reason, now, cancel=status == "cancelled")


def _workflow_gate(graph, report, now):
    """Reserve the run's workflow group from an evaluated report. Returns True when it holds."""
    attempt = graph.attempt
    if graph.cancel_requested_at is not None:
        finish_unstarted(graph, now, "cancelled", "cancelled", "cancelled")
        return False
    evaluated = (report or {}).get("workflow_concurrency")
    if not isinstance(evaluated, dict) or evaluated.get("error") or not evaluated.get("group"):
        detail = (evaluated or {}).get("error") if isinstance(evaluated, dict) else None
        error = {
            "code": "concurrency_invalid",
            "reason": str((detail or {}).get("reason") or "The workflow concurrency group is invalid.")[:500],
        }
        finish_unstarted(graph, now, "failed", "failure", "concurrency_invalid", error=error)
        return False
    slot = concurrency.reserve(attempt, None, evaluated, now)
    if slot.status == "cancelled":
        request_run_cancel(attempt, now, reason=slot.reason)
    return slot.status == "holding"


# --------------------------------------------------------------------------- advance / refresh


def advance(attempt_id):
    """Create job rows for every template whose needs have settled, then refresh the attempt.

    Safe to call repeatedly and concurrently: the job identity constraint makes a lost race a
    no-op. Raises Unavailable when the evaluator cannot run; the reconciler retries later.
    """
    for _ in range(MAX_GRAPH_TEMPLATES + 1):
        with transaction.atomic():
            graph, rows = _load(attempt_id)
            if graph is None:
                return
            if graph.attempt.status not in (*ACTIVE_ATTEMPT, "recovery_required"):
                return
            spec = graph.contexts.get(WORKFLOW_CONCURRENCY_KEY)
            slot = concurrency.workflow_slot(graph.attempt) if spec else None
            if slot is not None and slot.status != "holding":
                # Waiting for the workflow group, or ended without it: nothing may start.
                refresh_attempt(graph.attempt, graph=graph, rows=rows)
                return
            needs_slot = bool(spec) and slot is None
            grouped = _group(rows)
            ready = _ready(graph, grouped)
            if not ready:
                refresh_attempt(graph.attempt, graph=graph, rows=rows)
                return
            outputs = _outputs_for(rows)
            batch, oversized = plan_batch(graph, grouped, ready, outputs)
            request, batch, too_large = fit_request(
                graph, grouped, batch, outputs, workflow_concurrency=spec if needs_slot else None
            )
            cancel_seen = graph.cancel_requested_at

        report = run_evaluator(request) if request is not None else {"jobs": {}}
        for job_id in oversized:
            report["jobs"][job_id] = {
                "run": False,
                "cells": [],
                "error": {
                    "code": "needs_outputs_too_large",
                    "reason": f"The outputs this job needs exceed {MAX_NEEDS_CONTEXT_BYTES} bytes.",
                },
            }
        for job_id in too_large:
            report["jobs"][job_id] = {
                "run": False,
                "cells": [],
                "error": {
                    "code": "evaluation_input_too_large",
                    "reason": "This job's strategy and contexts exceed the evaluator's input bound.",
                },
            }
        chosen = [j for j in ready if j in batch or j in oversized or j in too_large]

        with transaction.atomic():
            graph, rows = _load(attempt_id)
            if graph.attempt.status not in (*ACTIVE_ATTEMPT, "recovery_required"):
                return
            if graph.cancel_requested_at != cancel_seen:
                # The report was computed without the cancellation; evaluate again.
                continue
            grouped = _group(rows)
            now_ready = _ready(graph, grouped)
            if [j for j in chosen if j in now_ready] != chosen:
                continue
            if needs_slot:
                if concurrency.workflow_slot(graph.attempt) is not None:
                    continue
                if not _workflow_gate(graph, report, timezone.now()):
                    refresh_attempt(graph.attempt, graph=graph)
                    return
            try:
                with transaction.atomic():
                    _materialize(graph, grouped, chosen, report, _outputs_for(rows))
            except IntegrityError as exc:
                # Only a concurrent advance inserting the same job identity is a lost race.
                if "UNIQUE constraint failed" not in str(exc):
                    raise
                continue
    with transaction.atomic():
        graph, rows = _load(attempt_id)
        if graph is not None:
            refresh_attempt(graph.attempt, graph=graph, rows=rows)


def advance_quietly(attempt_id):
    """Advance after a commit where the caller's own result must not depend on the evaluator."""
    try:
        advance(attempt_id)
    except Unavailable:
        # The reconciler re-advances attempts whose graph is incomplete.
        pass


def _failed_without_continue(row):
    return row.conclusion == "failure" and not (row.plan or {}).get("continue_on_error")


def derive_status(rows, *, complete, cancel_requested, concurrency_pending=False):
    """Return (status, reason) for an attempt from its job rows."""
    statuses = {r.status for r in rows}
    for status in ("recovery_required", "cancelling", "running", "leased", "cleaning"):
        if status in statuses:
            reason = next(r.reason for r in rows if r.status == status)
            return status, reason or status
    if "waiting" in statuses or not complete:
        if concurrency_pending:
            return "waiting", "concurrency_pending"
        return "waiting", "waiting_for_jobs" if rows else "queued"
    if cancel_requested:
        cancelled = [r for r in rows if r.status == "cancelled"]
        return "cancelled", (cancelled[0].reason if cancelled else "") or "cancelled"
    failed = [r for r in rows if _failed_without_continue(r)]
    if failed:
        return "failed", failed[0].reason or "job_failed"
    cancelled = [r for r in rows if r.status == "cancelled"]
    if cancelled:
        return "cancelled", cancelled[0].reason or "cancelled"
    return "succeeded", "completed"


def refresh_attempt(attempt, *, graph=None, rows=None):
    """Derive and store the attempt status from its jobs; emit workflow_run when it finishes.

    Call inside the transaction that changed a job. Pending and terminal attempts are untouched.
    """
    attempt.refresh_from_db(fields=["status", "reason"])
    if attempt.status in TERMINAL_ATTEMPT or attempt.status == "pending":
        return attempt.status
    if graph is None:
        graph = ActionAttemptGraph.objects.filter(attempt=attempt).first()
    if rows is None:
        rows = list(ActionJob.objects.filter(attempt=attempt).order_by("id"))
    complete = graph is None or set(graph.templates) <= {r.job_id for r in rows}
    cancel_requested = graph is not None and graph.cancel_requested_at is not None
    status, reason = derive_status(
        rows,
        complete=complete,
        cancel_requested=cancel_requested,
        concurrency_pending=concurrency.has_pending(attempt),
    )
    if status != attempt.status or reason != attempt.reason:
        attempt.status = status
        attempt.reason = reason[:64]
        attempt.save(update_fields=["status", "reason"])
        if status in ("succeeded", "failed", "cancelled"):
            _emit_workflow_run(attempt, rows, status)
    # Groups are released only once their owner is terminal, which this refresh may just have seen.
    concurrency.release_finished(attempt)
    return status


def _emit_workflow_run(attempt, rows, status):
    from . import events as actions_events
    from . import sources as actions_sources

    plan = (rows[0].plan if rows else {}) or {}
    conclusion = {"succeeded": "success", "failed": "failure", "cancelled": "cancelled"}[status]
    default_ref, default_oid = actions_sources.default_branch_info(attempt.repo)
    actions_events.capture_sql_event(
        attempt.repo,
        "workflow_run",
        "completed",
        f"workflow_run:{attempt.pk}:completed",
        actor=attempt.actor,
        ref=default_ref,
        peeled_commit=default_oid,
        origin_run_id=attempt.run_id,
        payload={
            "run_id": attempt.run_id,
            "attempt_id": attempt.pk,
            "workflow_path": attempt.run.path,
            "workflow_name": plan.get("workflow_name") or attempt.run.path,
            "head_sha": attempt.run.source_commit,
            "head_branch": plan.get("event_ref") or "",
            "default_branch": default_ref,
            "default_oid": default_oid,
            "conclusion": conclusion,
        },
    )


# --------------------------------------------------------------------------- cancellation


def cancel_job(job, now, reason):
    """Cancel one job: waiting or unpermitted jobs end now; launched jobs are asked to stop.

    Returns True when the job reached a terminal state here.
    """
    if job.status in TERMINAL_JOB:
        return False
    if job.status == "waiting":
        _finish(job, "cancelled", "cancelled", reason, now, cancel=True)
        return True
    launched = job.claims.filter(
        status__in=("leased", "running", "cleaning", "cancelling"), permit_id__isnull=False
    ).exists()
    if job.status in ("leased", "cancelling") and not launched:
        for claim in job.claims.filter(status__in=("leased", "cancelling"), permit_id__isnull=True):
            grants.revoke_claim_grants(claim, reason)
            claim.status = "cancelled"
            claim.reason = reason
            claim.finished_at = now
            claim.save(update_fields=["status", "reason", "finished_at"])
        _finish(job, "cancelled", "cancelled", reason, now, cancel=True)
        return True
    grants.revoke_job_grants(job, reason)
    job.cancel_requested = True
    fields = ["cancel_requested"]
    if job.status in ("leased", "running"):
        job.status = "cancelling"
        job.reason = reason
        fields += ["status", "reason"]
    elif job.status == "cleaning" and reason in CONCURRENCY_CANCEL_REASONS:
        job.reason = reason
        fields.append("reason")
    job.save(update_fields=fields)
    claim = job.claims.filter(status__in=("leased", "running")).first()
    if claim is not None:
        claim.status = "cancelling"
        claim.reason = reason
        claim.save(update_fields=["status", "reason"])
    return False


def request_run_cancel(attempt, now, *, reason=None):
    """Mark the attempt's run cancelled and cancel every unfinished job.

    A run that never acquired its workflow concurrency group has nothing to run, so all of its
    templates end cancelled here. `reason` overrides the per-job default reasons.
    """
    graph = ActionAttemptGraph.objects.select_related("attempt").filter(attempt=attempt).first()
    if graph is not None and graph.cancel_requested_at is None:
        graph.cancel_requested_at = now
        graph.save(update_fields=["cancel_requested_at"])
    for job in ActionJob.objects.filter(attempt=attempt).order_by("id"):
        default = "cancel_requested" if job.status in ACTIVE_JOB else "cancelled_before_permit"
        cancel_job(job, now, reason or default)
    slot = concurrency.workflow_slot(attempt) if graph is not None else None
    if slot is not None and slot.status in ("pending", "cancelled"):
        if slot.status == "pending":
            concurrency.cancel_slot(slot, reason or "cancelled", now)
        finish_unstarted(graph, now, "cancelled", "cancelled", reason or "cancelled")


def fail_fast(job, now):
    """Cancel the unfinished matrix siblings of a failed cell when its strategy is fail-fast."""
    plan = job.plan or {}
    if job.conclusion != "failure" or plan.get("continue_on_error") or not plan.get("fail_fast", True):
        return
    if not plan.get("matrix"):
        return
    siblings = ActionJob.objects.filter(attempt_id=job.attempt_id, job_id=job.job_id).exclude(pk=job.pk)
    for sibling in siblings.exclude(status__in=TERMINAL_JOB).order_by("id"):
        cancel_job(sibling, now, "fail_fast")


def active_siblings(job):
    """Number of launched matrix siblings, for `max-parallel`."""
    return JobAttempt.objects.filter(
        job__attempt_id=job.attempt_id,
        job__job_id=job.job_id,
        status__in=("leased", "running", "cleaning", "cancelling", "recovery_required"),
    ).count()


def capacity_wait_started_at(job):
    """When a waiting job started waiting for pool capacity.

    Time spent behind `max-parallel` or a concurrency group is not a capacity wait: the clock
    restarts when the job acquired its group, and when the latest matrix sibling finished if
    `max-parallel` was saturated at that moment, since only then did that sibling hold the slot
    this job waits on.
    """
    started = job.created_at
    acquired = concurrency.acquired_at(job)
    if acquired is not None and acquired > started:
        started = acquired
    max_parallel = (job.plan or {}).get("max_parallel")
    if not isinstance(max_parallel, int):
        return started
    siblings = ActionJob.objects.filter(attempt_id=job.attempt_id, job_id=job.job_id).exclude(pk=job.pk)
    latest = siblings.filter(finished_at__isnull=False).aggregate(latest=Max("finished_at"))["latest"]
    if latest is None or latest <= started:
        return started
    # Restart only when the parallel limit was full just before that sibling finished: the
    # launched siblings finishing then, plus those launched before then and still unfinished.
    finishing = siblings.filter(finished_at=latest, claims__isnull=False).distinct().count()
    running = siblings.filter(finished_at__isnull=True, claims__created_at__lt=latest).distinct().count()
    return latest if finishing + running >= max_parallel else started


def incomplete_attempt_ids(*, repo=None, limit=32):
    """Active graph-backed attempts with no active job: candidates for the reconciler to advance."""
    qs = ActionAttemptGraph.objects.filter(
        attempt__status__in=(*ACTIVE_ATTEMPT, "recovery_required")
    ).exclude(
        # Runs waiting for their workflow group advance when the group frees, not on every pass.
        attempt_id__in=concurrency.ActionConcurrency.objects.filter(
            job__isnull=True, status="pending"
        ).values("attempt_id")
    )
    if repo is not None:
        qs = qs.filter(attempt__repo=repo)
    out = []
    for graph in qs.order_by("attempt_id")[: limit * 4]:
        rows = list(ActionJob.objects.filter(attempt_id=graph.attempt_id).only("job_id", "status"))
        grouped = _group(rows)
        if _ready(graph, grouped) or (
            not any(r.status not in TERMINAL_JOB for r in rows)
        ):
            out.append(graph.attempt_id)
        if len(out) >= limit:
            break
    return out


