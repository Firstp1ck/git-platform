"""YAML Actions run records as the dispatch receipt returns them, and local dispatch inputs.

Shapes follow backend/hosting/actions/scheduler.py (serialize_run, serialize_attempt,
serialize_job, serialize_step, validate_dispatch_inputs) and the status tuples in
backend/hosting/models.py. The receipt is saved at admission, so its status can be any attempt
status and its job list can be empty.
"""

import math
import re

from gp_response import positive, safe, sha1, slug, text, timestamp

WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/\\$@\0]+\.(?:yml|yaml)")
INPUTS_LIMIT = 1024 * 1024
# Python's json module accepts integers of any size; beyond this they lose precision as numbers.
SAFE_INTEGER = 2**53 - 1
ATTEMPT_STATUSES = (
    "pending",
    "rejected",
    "invalidated",
    "waiting",
    "leased",
    "running",
    "cleaning",
    "cancelling",
    "recovery_required",
    "succeeded",
    "failed",
    "cancelled",
)
JOB_STATUSES = (
    "waiting",
    "leased",
    "running",
    "cleaning",
    "cancelling",
    "recovery_required",
    "succeeded",
    "failed",
    "cancelled",
    "skipped",
)
JOB_CONCLUSIONS = ("", "success", "failure", "cancelled", "skipped")
RUN_FIELDS = {
    "id",
    "number",
    "path",
    "event_name",
    "source_commit",
    "created_at",
    "status",
    "reason",
    "attempt_count",
    "latest_attempt",
    "attempts",
}
ATTEMPT_FIELDS = {
    "id",
    "attempt_number",
    "admission_id",
    "actor",
    "triggering_actor",
    "trigger_kind",
    "policy_id",
    "policy_version",
    "engine_revision",
    "inputs",
    "status",
    "reason",
    "diagnostics",
    "created_at",
    "jobs",
}
SUMMARY_FIELDS = ("id", "attempt_number", "admission_id", "status", "reason", "created_at")
JOB_FIELDS = {
    "id",
    "call_path",
    "job_id",
    "name",
    "matrix_key",
    "reused_from",
    "runner_label",
    "job_digest",
    "status",
    "conclusion",
    "reason",
    "cancel_requested",
    "created_at",
    "started_at",
    "finished_at",
    "published_at",
    "log_expires_at",
    "logs_available",
    "logs_expired",
    "claim_generation",
    "cleanup_verified",
    "steps",
}
STEP_FIELDS = {
    "ordinal",
    "phase",
    "step_id",
    "name",
    "status",
    "outcome",
    "conclusion",
    "exit_code",
    "signal_num",
    "outputs",
    "started_at",
    "finished_at",
}
JOBS_SHOWN = 20
INPUTS_SHOWN = 20
NOTE = (
    "This receipt records admission. Workers run jobs later, so the current status can differ."
    " Repeating this command with the same --request-id returns this receipt."
)


class InputError(ValueError):
    """A local inputs file problem; the message never contains an input value."""


def sha256(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def workflow_path(value):
    return isinstance(value, str) and len(value) <= 255 and bool(WORKFLOW_PATH.fullmatch(value))


def clean(value):
    return "\0" not in value and not re.search(r"[\ud800-\udfff]", value)


def name_label(name):
    return safe(name[:64]) + ("\u2026" if len(name) > 64 else "")


def scalar(value):
    """A value the server accepts for a declared input: string, boolean or finite number."""
    if isinstance(value, bool):
        return True
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, int):
        return abs(value) <= SAFE_INTEGER
    return isinstance(value, float) and math.isfinite(value)


def check_inputs(values):
    """Raise InputError unless `values` is a flat object of strings, booleans and numbers."""
    if not isinstance(values, dict):
        raise InputError("Dispatch inputs must be one JSON object of input names and values.")
    for name, value in values.items():
        if not name or not clean(name):
            raise InputError(
                "Dispatch input names must be nonempty text without NUL or unpaired surrogates."
            )
        shown = name_label(name)
        if value is None or isinstance(value, (list, dict)):
            raise InputError(
                f"Dispatch input {shown} must be a string, boolean or number;"
                " null, arrays and objects are refused."
            )
        if isinstance(value, str) and not clean(value):
            raise InputError(f"Dispatch input {shown} contains NUL or an unpaired surrogate.")
        if not scalar(value):
            raise InputError(
                f"Dispatch input {shown} is out of range. Use a finite number of at most"
                f" {SAFE_INTEGER} in magnitude, or a string."
            )
    return values


def number(value):
    # The server stores any whole number as an integer, so a sent 1e20 comes back as 10**20.
    return type(value) is int or (type(value) is float and math.isfinite(value))


def normalized(sent, saved):
    """Whether the server's normalized value can come from the submitted one.

    The server coerces "true"/"false" strings for boolean inputs and numeric strings for number
    inputs, and stores whole numbers as integers.
    """
    if isinstance(sent, bool):
        return saved is sent
    if number(sent):
        return number(saved) and saved == sent
    if isinstance(saved, str):
        return saved == sent
    if isinstance(saved, bool):
        return sent.lower() == ("true" if saved else "false")
    if not number(saved):
        return False
    try:
        return float(sent) == saved
    except ValueError:
        return False


def saved_inputs(sent, saved):
    return (
        isinstance(saved, dict)
        and all(
            isinstance(key, str)
            and key
            and clean(key)
            and (number(value) or (isinstance(value, (bool, str)) and scalar(value)))
            for key, value in saved.items()
        )
        # The server adds declared defaults, so the receipt may hold more names than were sent.
        and all(key in saved and normalized(value, saved[key]) for key, value in sent.items())
    )


def nullable(value, check):
    return value is None or check(value)


def count(value):
    return type(value) is int and 0 <= value < 2**53


def label(value, limit):
    return isinstance(value, str) and len(value) <= limit and clean(value)


def step(row):
    return (
        isinstance(row, dict)
        and row.keys() == STEP_FIELDS
        and count(row["ordinal"])
        and all(label(row[key], 255) for key in ("phase", "step_id", "name", "status"))
        and all(label(row[key], 32) for key in ("outcome", "conclusion"))
        and all(nullable(row[key], lambda v: type(v) is int) for key in ("exit_code", "signal_num"))
        and isinstance(row["outputs"], dict)
        and all(nullable(row[key], timestamp) for key in ("started_at", "finished_at"))
    )


def job(row):
    return (
        isinstance(row, dict)
        and row.keys() == JOB_FIELDS
        and positive(row["id"])
        and text(row["call_path"], 255)
        and text(row["job_id"], 128)
        and text(row["name"], 1000)
        and label(row["matrix_key"], 128)
        # A first attempt reuses nothing.
        and row["reused_from"] is None
        and label(row["runner_label"], 64)
        and label(row["job_digest"], 64)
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
        and len(row["steps"]) <= 1000
        and all(map(step, row["steps"]))
    )


def attempt(args, row, identity):
    return (
        isinstance(row, dict)
        and row.keys() == ATTEMPT_FIELDS
        and positive(row["id"])
        and row["attempt_number"] == 1
        and type(row["attempt_number"]) is int
        and positive(row["admission_id"])
        and slug(row["actor"])
        # A manual dispatch records no event actor, so both name the submitter.
        and row["triggering_actor"] == row["actor"]
        and (identity is None or row["triggering_actor"] == identity["user"])
        and row["trigger_kind"] == "manual"
        and positive(row["policy_id"])
        and row["policy_id"] == args.policy
        and positive(row["policy_version"])
        and text(row["engine_revision"], 64)
        and saved_inputs(args.inputs, row["inputs"])
        and row["status"] in ATTEMPT_STATUSES
        and label(row["reason"], 64)
        and isinstance(row["diagnostics"], list)
        and len(row["diagnostics"]) <= 1000
        and all(isinstance(item, dict) for item in row["diagnostics"])
        and timestamp(row["created_at"])
        and isinstance(row["jobs"], list)
        and len(row["jobs"]) <= 4096
        and all(map(job, row["jobs"]))
        and len({item["id"] for item in row["jobs"]}) == len(row["jobs"])
    )


def dispatched(args, data, identity=None):
    """The receipt is the first attempt of a new workflow_dispatch run for this policy and commit."""
    if not (isinstance(data, dict) and data.keys() == RUN_FIELDS):
        return False
    latest = data["latest_attempt"]
    summaries = data["attempts"]
    return (
        positive(data["id"])
        and positive(data["number"])
        and text(data["path"], 255)
        and len(data["path"].encode("utf-8")) <= 255
        and data["event_name"] == "workflow_dispatch"
        and sha1(data["source_commit"])
        and data["source_commit"] == args.oid
        and timestamp(data["created_at"])
        and data["attempt_count"] == 1
        and type(data["attempt_count"]) is int
        and attempt(args, latest, identity)
        and data["status"] == latest["status"]
        and data["reason"] == latest["reason"]
        and isinstance(summaries, list)
        and len(summaries) == 1
        and isinstance(summaries[0], dict)
        and summaries[0].keys() == set(SUMMARY_FIELDS)
        and all(
            type(summaries[0][key]) is type(latest[key]) and summaries[0][key] == latest[key]
            for key in SUMMARY_FIELDS
        )
    )


def job_line(row):
    conclusion = f"  {row['conclusion']}" if row["conclusion"] else ""
    reason = f"  ({safe(row['reason'])})" if row["reason"] else ""
    return f"  {safe(row['job_id'])}  {row['status']}{conclusion}{reason}  runs-on {safe(row['runner_label'])}"


def receipt_block(data):
    latest = data["latest_attempt"]
    names = sorted(latest["inputs"])
    # Only show names. Input values are available in the JSON receipt.
    inputs = ", ".join(map(name_label, names[:INPUTS_SHOWN]))
    if len(names) > INPUTS_SHOWN:
        inputs += f" ({len(names) - INPUTS_SHOWN} more)"
    reason = f" ({safe(data['reason'])})" if data["reason"] else ""
    lines = [
        f"Dispatched run {data['id']} (#{data['number']}): {safe(data['path'])}"
        f" at commit {data['source_commit']}.",
        f"Policy {latest['policy_id']} version {latest['policy_version']}  attempt"
        f" {latest['attempt_number']}  admission {latest['admission_id']}"
        f"  {latest['trigger_kind']} by {latest['triggering_actor']}  {latest['created_at']}",
        f"Recorded status {data['status']}{reason}",
        f"Inputs {len(names)}: {inputs}" if names else "Inputs none",
    ]
    jobs = latest["jobs"]
    lines.append(f"Jobs {len(jobs)}" if jobs else "Jobs none created yet")
    lines.extend(map(job_line, jobs[:JOBS_SHOWN]))
    if len(jobs) > JOBS_SHOWN:
        lines.append(f"  {len(jobs) - JOBS_SHOWN} more; see gp --json")
    lines.append(NOTE)
    return "\n".join(lines)
