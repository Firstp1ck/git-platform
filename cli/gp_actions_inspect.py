"""Read-only YAML Actions run inspection: `gp actions run list|show|jobs`.

Shapes follow backend/hosting/actions/views.py (runs, run_detail), scheduler.py (serialize_run,
serialize_attempt, serialize_job, serialize_step), hosting/api.py (newest) and the status and
phase tuples in hosting/models.py. Unlike the dispatch receipt in gp_actions_runs, a read can hold
any attempt: automatic or manual, rejected admissions without a policy, reruns that reuse jobs
from an earlier attempt, and runs whose latest attempt has no jobs. Every row is checked before
anything is printed, and summaries never show input or step output values.
"""

from gp_actions_runs import (
    ATTEMPT_FIELDS,
    ATTEMPT_STATUSES,
    JOB_CONCLUSIONS,
    JOB_FIELDS,
    JOB_STATUSES,
    RUN_FIELDS,
    STEP_FIELDS,
    SUMMARY_FIELDS,
    clean,
    count,
    label,
    nullable,
    sha256,
    workflow_path,
)
from gp_response import page, positive, safe, sha1, slug, text, timestamp

TRIGGER_KINDS = ("automatic", "manual")
STEP_PHASES = ("setup", "main", "post", "cleanup")
STEP_STATUSES = ("pending", "running", "completed", "skipped", "failed", "cancelled")
# A partial rerun copies only finished rows (scheduler.rerun keeps rows in graph.TERMINAL_JOB).
TERMINAL_JOB_STATUSES = ("succeeded", "failed", "cancelled", "skipped")
# Terminal output stays bounded; gp --json keeps every row.
JOBS_SHOWN = 100
STEPS_SHOWN = 30
ATTEMPTS_SHOWN = 20
DIAGNOSTICS_SHOWN = 10
INPUTS_SHOWN = 20
NAME_SHOWN = 80
REASON_SHOWN = 200
VALUES_NOTE = "Input and step output values are omitted here; gp --json returns them."


def string(value, limit=None):
    """Any clean text, possibly empty, within the model's column length when it has one."""
    return isinstance(value, str) and clean(value) and (limit is None or len(value) <= limit)


def integer(value):
    return type(value) is int


def step(row):
    return (
        isinstance(row, dict)
        and row.keys() == STEP_FIELDS
        and positive(row["ordinal"])
        and row["phase"] in STEP_PHASES
        # SQLite stores the validator's full step identity even beyond CharField.max_length.
        and string(row["step_id"])
        and string(row["name"])
        and row["status"] in STEP_STATUSES
        and string(row["outcome"], 16)
        and string(row["conclusion"], 16)
        and nullable(row["exit_code"], integer)
        and nullable(row["signal_num"], integer)
        and isinstance(row["outputs"], dict)
        and all(string(key) for key in row["outputs"])
        and nullable(row["started_at"], timestamp)
        and nullable(row["finished_at"], timestamp)
    )


def job(row):
    if not (
        isinstance(row, dict)
        and row.keys() == JOB_FIELDS
        and positive(row["id"])
        and text(row["call_path"], 255)
        and text(row["job_id"], 128)
        # The server falls back to the job key only when the plan's name is empty.
        and string(row["name"])
        and row["name"] != ""
        and string(row["matrix_key"], 128)
        and nullable(row["reused_from"], positive)
        and label(row["runner_label"], 64)
        and sha256(row["job_digest"])
        and row["status"] in JOB_STATUSES
        and row["conclusion"] in JOB_CONCLUSIONS
        and label(row["reason"], 64)
        and type(row["cancel_requested"]) is bool
        and timestamp(row["created_at"])
        and all(
            nullable(row[key], timestamp)
            for key in ("started_at", "finished_at", "published_at", "log_expires_at")
        )
        and all(
            type(row[key]) is bool for key in ("logs_available", "logs_expired", "cleanup_verified")
        )
        and count(row["claim_generation"])
        and isinstance(row["steps"], list)
        and all(map(step, row["steps"]))
    ):
        return False
    steps = [(item["phase"], item["ordinal"]) for item in row["steps"]]
    reused = row["reused_from"]
    return (
        # scheduler.serialize_job orders a claim's steps by phase name, then ordinal.
        steps == sorted(set(steps))
        and not (row["logs_available"] and row["logs_expired"])
        and (not row["logs_available"] or row["published_at"] is not None)
        # Without a claim the job reports generation 0, no steps and no cleanup proof.
        and (row["claim_generation"] > 0 or (not steps and not row["cleanup_verified"]))
        # A reused row is a finished copy that points at the earlier row that ran.
        and (reused is None or (reused < row["id"] and row["status"] in TERMINAL_JOB_STATUSES))
    )


def attempt(row):
    if not (
        isinstance(row, dict)
        and row.keys() == ATTEMPT_FIELDS
        and positive(row["id"])
        and positive(row["attempt_number"])
        and positive(row["admission_id"])
        and slug(row["actor"])
        and slug(row["triggering_actor"])
        and row["trigger_kind"] in TRIGGER_KINDS
        and nullable(row["policy_id"], positive)
        and nullable(row["policy_version"], positive)
        and text(row["engine_revision"], 64)
        and isinstance(row["inputs"], dict)
        and all(string(key) for key in row["inputs"])
        and row["status"] in ATTEMPT_STATUSES
        and label(row["reason"], 64)
        and isinstance(row["diagnostics"], list)
        and all(isinstance(item, dict) for item in row["diagnostics"])
        and timestamp(row["created_at"])
        and isinstance(row["jobs"], list)
        and all(map(job, row["jobs"]))
    ):
        return False
    jobs = row["jobs"]
    ids = [item["id"] for item in jobs]
    identities = {(item["call_path"], item["job_id"], item["matrix_key"]) for item in jobs}
    return (
        # admission.admit records a policy for every attempt it does not reject.
        (row["policy_id"] is None) == (row["policy_version"] is None)
        and (row["policy_id"] is not None or row["status"] == "rejected")
        # scheduler.serialize_attempt orders jobs by row ID; each graph node appears once.
        and ids == sorted(set(ids))
        and len(identities) == len(jobs)
        # Only a rerun copies rows from an earlier attempt, and never a row of its own.
        and all(
            item["reused_from"] is None
            or (row["attempt_number"] > 1 and item["reused_from"] not in ids)
            for item in jobs
        )
    )


def summary(row):
    return (
        isinstance(row, dict)
        and row.keys() == set(SUMMARY_FIELDS)
        and positive(row["id"])
        and positive(row["attempt_number"])
        and positive(row["admission_id"])
        and row["status"] in ATTEMPT_STATUSES
        and label(row["reason"], 64)
        and timestamp(row["created_at"])
    )


def run(row):
    """One serialize_run document, with its latest attempt consistent with the history."""
    if not (
        isinstance(row, dict)
        and row.keys() == RUN_FIELDS
        and positive(row["id"])
        and positive(row["number"])
        and workflow_path(row["path"])
        and len(row["path"].encode("utf-8")) <= 255
        and text(row["event_name"], 64)
        and sha1(row["source_commit"])
        and timestamp(row["created_at"])
        and row["status"] in ATTEMPT_STATUSES
        and label(row["reason"], 64)
        and count(row["attempt_count"])
        and isinstance(row["attempts"], list)
        and all(map(summary, row["attempts"]))
    ):
        return False
    history = row["attempts"]
    latest = row["latest_attempt"]
    total = row["attempt_count"]
    # Attempt numbers count up from 1 without gaps and come newest first.
    if len(history) != total or any(
        item["attempt_number"] != total - index for index, item in enumerate(history)
    ):
        return False
    if len({item["id"] for item in history}) != total:
        return False
    if len({item["admission_id"] for item in history}) != total:
        return False
    if latest is None:
        return total == 0 and row["status"] == "rejected" and row["reason"] == ""
    return (
        total > 0
        and attempt(latest)
        and row["status"] == latest["status"]
        and row["reason"] == latest["reason"]
        and all(
            type(history[0][key]) is type(latest[key]) and history[0][key] == latest[key]
            for key in SUMMARY_FIELDS
        )
    )


def runs_page(args, data):
    if not (isinstance(data, dict) and page(data, args.before, run)):
        return False
    numbers = [row["number"] for row in data["items"]]
    return len(set(numbers)) == len(numbers)


def detail(args, data):
    return run(data) and data["id"] == args.run


def clip(value, limit):
    shown = safe(value[:limit])
    return shown + "…" if len(value) > limit else shown


def reason(value):
    return f" ({clip(value, REASON_SHOWN)})" if value else ""


def more(hidden, args, action):
    return f"  {hidden} more; see {follow(args, action)}"


def follow(args, action, *, machine=True):
    account = f" --account {args.account}" if getattr(args, "account", None) else ""
    flag = " --json" if machine else ""
    return f"gp{account}{flag} {action}"


def run_line(row):
    return (
        f"{row['id']}  #{row['number']}  {row['status']}{reason(row['reason'])}"
        f"  {clip(row['event_name'], 64)}  {row['source_commit']}"
        f"  attempts {row['attempt_count']}  {clip(row['path'], 255)}"
    )


def list_block(args, data):
    rows = data["items"]
    if not rows:
        return "No older Actions runs." if args.before else "No Actions runs."
    lines = list(map(run_line, rows))
    if data["next"] is not None:
        lines.append(
            "Next page: "
            + follow(args, f"actions run list {args.id} --before {data['next']}", machine=False)
        )
    lines.append(
        "The first column is the run ID; #N is the repository's run number. Show one with "
        + follow(args, f"actions run show {args.id} RUN", machine=False)
        + "."
    )
    return "\n".join(lines)


def names(values):
    shown = sorted(values)
    joined = ", ".join(clip(name, 64) for name in shown[:INPUTS_SHOWN])
    if len(shown) > INPUTS_SHOWN:
        joined += f" ({len(shown) - INPUTS_SHOWN} more)"
    return joined


def actors(latest):
    if latest["actor"] == latest["triggering_actor"]:
        return f"Started by {latest['actor']}"
    if latest["attempt_number"] > 1 and latest["trigger_kind"] == "manual":
        return f"Started by {latest['actor']}; this attempt was requested by {latest['triggering_actor']}"
    return f"Acts for {latest['actor']}; recorded for {latest['triggering_actor']}"


def diagnostic_line(row):
    parts = [
        clip(row[key], REASON_SHOWN)
        for key in ("code", "reason")
        if isinstance(row.get(key), str) and row[key]
    ]
    return "    " + ("  ".join(parts) if parts else "(no code or reason; see gp --json)")


def missing_jobs(data):
    latest = data["latest_attempt"]
    if latest is None:
        return "Jobs none: the server recorded no attempt for this run."
    why = reason(latest["reason"])
    if latest["status"] == "rejected":
        return f"Jobs none: admission was rejected{why}, so no jobs were created."
    if latest["status"] == "invalidated":
        return f"Jobs none: the attempt was invalidated{why} before jobs were created."
    if latest["status"] in ("pending", "waiting"):
        return f"Jobs none created yet: the attempt is {latest['status']}{why}."
    return f"Jobs none in the latest attempt ({latest['status']}{why})."


def tally(jobs):
    counts = {}
    for row in jobs:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    parts = [f"{counts[status]} {status}" for status in JOB_STATUSES if status in counts]
    reused = sum(row["reused_from"] is not None for row in jobs)
    if reused:
        parts.append(f"{reused} reused")
    return ", ".join(parts)


def heading(data):
    return f"Run {data['id']} (#{data['number']}): {clip(data['path'], 255)}"


def show_block(args, data):
    latest = data["latest_attempt"]
    lines = [
        heading(data),
        f"Event {clip(data['event_name'], 64)} at commit {data['source_commit']}  created {data['created_at']}",
        f"Status {data['status']}{reason(data['reason'])}  attempts {data['attempt_count']}",
    ]
    if latest is not None:
        policy = (
            f"Policy {latest['policy_id']} version {latest['policy_version']}"
            if latest["policy_id"] is not None
            else "No approved policy"
        )
        lines += [
            f"Latest attempt {latest['attempt_number']}  admission {latest['admission_id']}"
            f"  {latest['trigger_kind']}  {latest['created_at']}",
            f"  {actors(latest)}",
            f"  {policy}  engine {clip(latest['engine_revision'], 64)}",
        ]
        inputs = latest["inputs"]
        lines.append(f"  Inputs {len(inputs)}: {names(inputs)}" if inputs else "  Inputs none")
        diagnostics = latest["diagnostics"]
        if diagnostics:
            lines.append(f"  Diagnostics {len(diagnostics)}")
            lines.extend(map(diagnostic_line, diagnostics[:DIAGNOSTICS_SHOWN]))
            if len(diagnostics) > DIAGNOSTICS_SHOWN:
                lines.append(
                    more(
                        len(diagnostics) - DIAGNOSTICS_SHOWN,
                        args,
                        f"actions run show {args.id} {args.run}",
                    )
                )
        jobs = latest["jobs"]
        if jobs:
            lines.append(f"Jobs {len(jobs)}: {tally(jobs)}")
            waiting = [row for row in jobs if row["status"] == "waiting" and row["reason"]]
            for row in waiting[:INPUTS_SHOWN]:
                matrix = f"  matrix {clip(row['matrix_key'], 128)}" if row["matrix_key"] else ""
                lines.append(
                    f"  {row['id']}  {clip(row['job_id'], NAME_SHOWN)}{matrix}"
                    f"  waiting ({clip(row['reason'], REASON_SHOWN)})"
                )
            if len(waiting) > INPUTS_SHOWN:
                lines.append(
                    more(
                        len(waiting) - INPUTS_SHOWN, args, f"actions run show {args.id} {args.run}"
                    )
                )
            lines.append(
                "Job details: "
                + follow(args, f"actions run jobs {args.id} {args.run}", machine=False)
            )
        else:
            lines.append(missing_jobs(data))
    else:
        lines.append(missing_jobs(data))
    history = data["attempts"]
    if history:
        lines.append("Attempt history (newest first):")
        for row in history[:ATTEMPTS_SHOWN]:
            lines.append(
                f"  {row['attempt_number']}  admission {row['admission_id']}"
                f"  {row['status']}{reason(row['reason'])}  {row['created_at']}"
            )
        if len(history) > ATTEMPTS_SHOWN:
            lines.append(
                more(len(history) - ATTEMPTS_SHOWN, args, f"actions run show {args.id} {args.run}")
            )
    lines.append(VALUES_NOTE)
    return "\n".join(lines)


def logs(row):
    if row["logs_available"]:
        return "logs available"
    if row["logs_expired"]:
        return "logs expired"
    return "logs not published"


def step_line(row):
    title = row["name"] or row["step_id"] or "(unnamed)"
    parts = [f"    {row['phase']} {row['ordinal']}  {clip(title, NAME_SHOWN)}  {row['status']}"]
    if row["outcome"]:
        parts.append(f"outcome {safe(row['outcome'])}")
    if row["conclusion"]:
        parts.append(f"conclusion {safe(row['conclusion'])}")
    if row["exit_code"] is not None:
        parts.append(f"exit {row['exit_code']}")
    if row["signal_num"] is not None:
        parts.append(f"signal {row['signal_num']}")
    if row["outputs"]:
        parts.append(f"outputs {len(row['outputs'])}")
    return "  ".join(parts)


def job_lines(args, row):
    key = clip(row["job_id"], NAME_SHOWN)
    head = f"  {row['id']}  {key}"
    if row["name"] != row["job_id"]:
        head += f"  “{clip(row['name'], NAME_SHOWN)}”"
    if row["matrix_key"]:
        head += f"  matrix {clip(row['matrix_key'], 128)}"
    conclusion = f" {row['conclusion']}" if row["conclusion"] else ""
    head += f"  {row['status']}{conclusion}{reason(row['reason'])}"
    lines = [head]
    details = [f"runs-on {clip(row['runner_label'], 64)}", logs(row)]
    if row["call_path"] != ".":
        details.insert(0, f"call {clip(row['call_path'], NAME_SHOWN)}")
    if row["reused_from"] is not None:
        details.append(f"reused from job {row['reused_from']}")
    if row["cancel_requested"]:
        details.append("cancel requested")
    lines.append("    " + "  ".join(details))
    steps = row["steps"]
    if not steps:
        lines.append("    Steps none recorded")
    else:
        lines.extend(map(step_line, steps[:STEPS_SHOWN]))
        if len(steps) > STEPS_SHOWN:
            lines.append(
                "  "
                + more(len(steps) - STEPS_SHOWN, args, f"actions run jobs {args.id} {args.run}")
            )
    return lines


def jobs_block(args, data):
    latest = data["latest_attempt"]
    lines = [f"{heading(data)}  {data['status']}{reason(data['reason'])}"]
    if latest is None:
        lines.append(missing_jobs(data))
        return "\n".join(lines)
    lines.append(
        f"Attempt {latest['attempt_number']} of {data['attempt_count']}  admission"
        f" {latest['admission_id']}  {actors(latest)}"
    )
    jobs = latest["jobs"]
    if not jobs:
        lines.append(missing_jobs(data))
        return "\n".join(lines)
    lines.append(f"Jobs {len(jobs)}: {tally(jobs)}  (row ID, workflow job key)")
    for row in jobs[:JOBS_SHOWN]:
        lines.extend(job_lines(args, row))
    if len(jobs) > JOBS_SHOWN:
        lines.append(more(len(jobs) - JOBS_SHOWN, args, f"actions run jobs {args.id} {args.run}"))
    lines.append(VALUES_NOTE)
    return "\n".join(lines)
