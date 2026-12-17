"""YAML Actions run control: `gp actions run cancel|rerun ID RUN`.

Each command sends one POST to backend/hosting/actions/views.py (run_cancel, run_rerun) and
checks the reply against scheduler.serialize_run and what the operation records before
views._write_then_advance asks the graph to advance:

- scheduler.cancel_run invalidates a pending attempt (`cancelled_before_permit`) or asks every
  unfinished job of the latest attempt to stop through graph.request_run_cancel; the attempt status
  then comes from graph.derive_status and can still be active while jobs finish and clean up.
- scheduler.rerun appends a manual attempt numbered one past the previous terminal attempt, waiting
  with `rerun_queued`. Its job list holds only rows copied from the previous attempt
  (`reused_from`); the jobs that run again are created after the write commits.

The server saves the reply under the request ID, so a replay returns the receipt as it was first
recorded, possibly for an attempt that has finished since. Summaries never show input or step
output values.
"""

import re

from gp_actions_inspect import (
    VALUES_NOTE,
    clip,
    detail,
    follow,
    reason,
    tally,
)
from gp_response import safe
from gp_transfer import UsageError

# Graph keys as graph._flatten builds them: a job ID, prefixed by the keys of the reusable
# workflow calls around it. The grammar matches requirements.JOB_KEY on the server.
JOB_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:/[A-Za-z_][A-Za-z0-9_-]*)*")
# views._rerun_body accepts 1 to 256 distinct keys of at most 128 characters (graph.MAX_JOB_KEY).
MAX_JOBS = 256
MAX_KEY = 128
TERMINAL_JOB = ("succeeded", "failed", "cancelled", "skipped")
TERMINAL_ATTEMPT = ("succeeded", "failed", "cancelled", "invalidated", "rejected")
# graph.derive_status reasons for an attempt that still waits for templates.
CANCEL_WAITING = ("waiting_for_jobs", "queued", "concurrency_pending")
REUSED_SHOWN = 50
KEYS_SHOWN = 20
CANCEL_NOTE = (
    "Cancellation is a request, not proof that work has stopped. Launched jobs stop at their next"
    " check, workspace cleanup still runs, and jobs gated on always() or cancelled() can still be"
    " created and run."
)
RERUN_NOTE = (
    "This receipt records admission. The scheduler creates the jobs that run again after it,"
    " so they are not listed here."
)
REPLAY_NOTE = (
    "A request ID that was used before returns the receipt saved then. It can describe an"
    " attempt that has finished since, and later attempts can exist."
)
FIND_KEYS = "The job key column of gp actions run jobs ID RUN lists them"


def jobs_hint(args):
    return f"{follow(args, f'actions run jobs {args.id} {args.run}', machine=False)}"


def body(args):
    """The POST body without request_id; every refusal happens before anything is sent.

    --job keys keep their order, because the server digests the body as sent: a retry with the
    same keys in another order is a different request.
    """
    if args.action == "actions_run_cancel":
        return {}
    failed, jobs = args.failed, args.jobs
    if failed and jobs:
        raise UsageError(
            "Use either --failed or --job KEY, not both. Without either, the whole run reruns."
        )
    if failed:
        return {"failed": True}
    if not jobs:
        return {}
    if len(jobs) > MAX_JOBS:
        raise UsageError(f"Select at most {MAX_JOBS} jobs with --job.")
    for key in jobs:
        if re.fullmatch(r"[0-9]+", key):
            raise UsageError(
                f"--job {safe(key[:MAX_KEY])} looks like a job row ID. --job takes a workflow job"
                f" or call key such as build or call/build; row IDs only select logs. {FIND_KEYS}."
            )
        if not 0 < len(key) <= MAX_KEY or not JOB_KEY.fullmatch(key):
            shown = clip(key, 64) if key else "(empty)"
            raise UsageError(
                f"Invalid --job {shown}. Use a workflow job or call key of at most {MAX_KEY}"
                f" characters, such as build or call/build. {FIND_KEYS}."
            )
    if len(set(jobs)) != len(jobs):
        raise UsageError("Each --job must name a distinct job key.")
    return {"jobs": list(jobs)}


def mode(args):
    if args.action == "actions_run_cancel":
        return "cancel"
    if args.failed:
        return "failed"
    return "jobs" if args.jobs else "full"


def history_finished(data):
    """Every attempt before the latest one is terminal: neither operation runs beside another."""
    return all(row["status"] in TERMINAL_ATTEMPT for row in data["attempts"][1:])


def cancelled(args, data):
    """A cancel receipt for this run: the latest attempt invalidated before launch, or cancelling."""
    if not detail(args, data) or data["latest_attempt"] is None or not history_finished(data):
        return False
    latest = data["latest_attempt"]
    if latest["status"] in ("pending", "rejected", "succeeded", "failed"):
        return False
    if latest["status"] == "invalidated":
        return latest["reason"] == "cancelled_before_permit"
    # graph.refresh_attempt derives the status again, so a waiting attempt no longer carries the
    # reason it was admitted with (such as rerun_queued).
    if latest["status"] == "waiting" and latest["reason"] not in CANCEL_WAITING:
        return False
    # graph.cancel_job ends a waiting job at once and marks every launched one cancel_requested.
    return all(row["status"] in TERMINAL_JOB or row["cancel_requested"] for row in latest["jobs"])


def selected(key, keys):
    """Whether the selection reruns this template: the key itself or a call that contains it."""
    return any(key == item or key.startswith(item + "/") for item in keys)


def reran(args, data, identity=None):
    """A rerun receipt for this run as recorded at admission, for the requested selection."""
    if not detail(args, data) or data["latest_attempt"] is None or not history_finished(data):
        return False
    latest = data["latest_attempt"]
    rows = latest["jobs"]
    if not (
        latest["attempt_number"] >= 2
        and latest["trigger_kind"] == "manual"
        and latest["status"] == "waiting"
        and latest["reason"] == "rerun_queued"
        and latest["diagnostics"] == []
        and latest["policy_id"] is not None
        # The receipt names the account that asked for this attempt.
        and (identity is None or latest["triggering_actor"] == identity["user"])
        # Only copied rows exist at admission; fresh jobs come after the write commits.
        and all(row["reused_from"] is not None for row in rows)
    ):
        return False
    match mode(args):
        case "full":
            return rows == []
        case "failed":
            # Every template with a failed or cancelled row runs again.
            return all(row["status"] in ("succeeded", "skipped") for row in rows)
        case "jobs":
            return not any(selected(row["job_id"], args.jobs) for row in rows)
    return False


def selection(args):
    match mode(args):
        case "full":
            return "the whole run"
        case "failed":
            return "failed and cancelled jobs, plus the jobs that depend on them"
    keys = args.jobs
    shown = ", ".join(clip(key, 64) for key in keys[:KEYS_SHOWN])
    if len(keys) > KEYS_SHOWN:
        shown += f" ({len(keys) - KEYS_SHOWN} more)"
    noun = "job" if len(keys) == 1 else "jobs"
    return f"{noun} {shown}, every matrix cell of them and the jobs that depend on them"


def target(data):
    return f"run {data['id']} (#{data['number']}): {clip(data['path'], 255)}"


def progress(args):
    show = follow(args, f"actions run show {args.id} {args.run}", machine=False)
    return f"Check current progress with {show} and {jobs_hint(args)}."


def cancel_block(args, data):
    latest = data["latest_attempt"]
    lines = [
        f"Cancellation requested for {target(data)}",
        f"Attempt {latest['attempt_number']} of {data['attempt_count']}  admission"
        f" {latest['admission_id']}  recorded status {latest['status']}{reason(latest['reason'])}",
    ]
    if latest["status"] == "invalidated":
        lines.append(
            "The attempt had not launched, so the server invalidated it before any job ran."
        )
    jobs = latest["jobs"]
    if jobs:
        finishing = sum(row["status"] not in TERMINAL_JOB for row in jobs)
        lines.append(f"Jobs {len(jobs)}: {tally(jobs)}")
        if finishing:
            lines.append(f"  {finishing} still stopping or cleaning up after the cancel request.")
    else:
        lines.append("Jobs none recorded in this attempt.")
    lines.append(CANCEL_NOTE)
    lines.append(progress(args))
    if args.request_id:
        lines.append(REPLAY_NOTE)
    return "\n".join(lines)


def rerun_block(args, data):
    latest = data["latest_attempt"]
    requester = latest["triggering_actor"]
    acting = f"; acts for {latest['actor']}" if latest["actor"] != requester else ""
    lines = [
        f"Rerun admitted for {target(data)}",
        f"Attempt {latest['attempt_number']} of {data['attempt_count']}  admission"
        f" {latest['admission_id']}  manual, requested by {requester}{acting}"
        f"  {latest['created_at']}",
        f"Selection: {selection(args)}",
        f"Recorded status {latest['status']}{reason(latest['reason'])}",
    ]
    rows = latest["jobs"]
    if rows:
        lines.append(f"Reused {len(rows)} finished rows from earlier attempts:")
        for row in rows[:REUSED_SHOWN]:
            matrix = f"  matrix {clip(row['matrix_key'], 128)}" if row["matrix_key"] else ""
            conclusion = f" {row['conclusion']}" if row["conclusion"] else ""
            lines.append(
                f"  {row['id']}  {clip(row['job_id'], 80)}{matrix}  {row['status']}{conclusion}"
                f"  reused from job {row['reused_from']}"
            )
        if len(rows) > REUSED_SHOWN:
            lines.append(f"  {len(rows) - REUSED_SHOWN} more; see gp --json")
    else:
        lines.append("Reused none: every job runs again.")
    lines.append(RERUN_NOTE)
    lines.append(progress(args))
    if args.request_id:
        lines.append(REPLAY_NOTE)
    lines.append(VALUES_NOTE)
    return "\n".join(lines)


def warning(args):
    """The pre-send notice printed with the request ID."""
    target = f"Actions run {args.run} in repository {args.id}"
    if args.action == "actions_run_cancel":
        return (
            f"Request cancellation of {target}. Launched jobs stop asynchronously and cleanup"
            " still runs."
        )
    return (
        f"Start a new attempt of {target} for {selection(args)}. Each new request ID can start"
        " another attempt."
    )


def hint(args, status, code):
    """Extra terminal guidance for a refused cancel or rerun."""
    show = follow(args, f"actions run show {args.id} {args.run}", machine=False)
    jobs = jobs_hint(args)
    rerun = args.action == "actions_run_rerun"
    match code:
        case "not_found" if status == 404:
            return (
                f" Use the numeric run ID from {follow(args, f'actions run list {args.id}', machine=False)},"
                " not the #N run number. An older server may not support cancelling or rerunning"
                " Actions runs."
            )
        case "repository_not_found" if status == 404:
            return f" Check the repository ID and your membership with {follow(args, 'repo list', machine=False)}."
        case "forbidden" if status == 403:
            verb = "Rerunning" if rerun else "Cancelling"
            return f" {verb} Actions runs needs write access with an unrestricted account token."
        case "request_id_conflict":
            what = "run or selection (--failed, or --job keys in their order)" if rerun else "run"
            return (
                f" That request ID was used for a different {what}. Repeat the original command"
                " exactly, or omit --request-id for a new request."
            )
        case "actions_run_finished":
            return f" The latest attempt has already finished. Check {show}; a rerun starts a new attempt."
        case "actions_run_active":
            return f" Wait for the current attempt to finish, or cancel it, and check {show}."
        case "actions_rerun_nothing_failed":
            return f" No job failed or was cancelled in the latest attempt. Check {jobs}, or select jobs with --job KEY."
        case "actions_rerun_unknown_job":
            return f" Use a workflow job or call key from the job key column of {jobs}, not a row ID or display name."
        case "actions_rerun_requires_full":
            return (
                " A job outside the selection did not finish or an artifact it produced is gone."
                " Rerun the whole run by omitting --failed and --job; gp never widens a selection"
                " itself."
            )
        case "actions_rerun_unavailable":
            return " This run has no executable job plan. Dispatch a new run instead."
        case "actions_rerun_actor_unauthorized":
            return " The run's original actor is inactive or lost push access. Dispatch a new run instead."
        case "actions_execution_disabled":
            return f" The operator has not enabled execution. Check {follow(args, 'actions manifest', machine=False)}."
        case (
            "actions_policy_disabled" | "actions_approval_mismatch" | "actions_trigger_not_approved"
        ):
            return (
                " The workflow's current approval no longer covers this run. Check"
                f" {follow(args, f'actions workflow list {args.id}', machine=False)}."
            )
        case "actions_pool_unavailable" | "actions_pool_policy_changed":
            return " An original runner pool is no longer eligible or changed policy. Dispatch a new run, or ask the operator."
        case "actions_source_pin_missing":
            return " The run's commit is no longer available. Dispatch a new run."
        case "actions_queue_full":
            return " Wait for queued runs to finish before rerunning."
        case "invalid_input" if status == 400:
            return (
                " An older server may not accept this selection. Check the gp and server versions."
            )
    return ""
