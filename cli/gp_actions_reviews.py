"""Review explicit gates from the latest Actions run attempt."""

import json
import re

from gp_actions_control import JOB_KEY, MAX_KEY
from gp_actions_deployments import instant
from gp_actions_inspect import TERMINAL_JOB_STATUSES, string
from gp_actions_variables import revision, valid_environment
from gp_response import positive
from gp_transfer import UsageError

RETRY = (
    " Keep the same server, account, repository, run, decision and comment."
    " Preserve environment spelling and the order of environments and gates."
    " Never substitute newer gate IDs."
)
ERRORS = {
    "invalid_credentials": "Check your account credentials.",
    "forbidden": "Check repository membership, token permissions and reviewer access.",
    "not_found": "Check repository access, run ID and environment names.",
    "invalid_input": "Check the environments, gates and comment length.",
    "actions_self_review": "You cannot review a run you started.",
    "actions_environment_not_pending": "An environment no longer has jobs awaiting review.",
    "actions_deployments_changed": "The gate selection no longer matches the pending jobs.",
    "request_id_conflict": "That request ID belongs to a different request.",
    "redirect": "Refused HTTP redirect.",
    "service_unavailable": "The service is unavailable.",
}
DECISIONS = {"actions_review_approve": "approved", "actions_review_reject": "rejected"}
GATE_FIELDS = {"id", "environment", "job_id", "matrix_key"}
PENDING_FIELDS = GATE_FIELDS | {
    "job_name",
    "wait_timer_ends_at",
    "expires_at",
    "current_user_can_approve",
}


def problem(status, code):
    if code in ERRORS:
        detail = ERRORS[code]
        if code in ("actions_environment_not_pending", "actions_deployments_changed"):
            detail += " Check gp actions deployment pending ID RUN before a new decision."
        return code, detail
    if status == 404:
        return "http_error", ERRORS["not_found"]
    return "http_error", "The deployment review request failed."


def endpoint(args, root):
    path = f"{root}/runs/{args.run}/pending_deployments"
    if args.action == "actions_review_pending":
        return path, None
    if (
        not 1 <= len(args.environment) <= 50
        or not all(map(valid_environment, args.environment))
        or len(set(map(str.lower, args.environment))) != len(args.environment)
    ):
        raise UsageError("Select 1 to 50 distinct environment names.")
    if (
        not all(re.fullmatch(r"[1-9][0-9]{0,18}", v) and revision(int(v)) for v in args.gate)
        or len(set(args.gate)) != len(args.gate)
        or len(args.gate) < len(args.environment)
    ):
        raise UsageError("Include every pending gate ID for each selected environment once.")
    if not string(args.comment, 1000):
        raise UsageError("Use a review comment of at most 1000 characters without NUL.")
    return path, dict(
        environments=",".join(args.environment),
        gates=",".join(args.gate),
        state=DECISIONS[args.action],
        comment=args.comment,
    )


def validate(args, data):
    if not (
        data.keys() == {"run_id", "attempt", "items"}
        and positive(data["run_id"])
        and data["run_id"] == args.run
        and positive(data["attempt"])
        and isinstance(data["items"], list)
    ):
        return False
    decision = DECISIONS.get(args.action)
    fields = GATE_FIELDS | {"status"} if decision else PENDING_FIELDS
    gates, jobs, names = set(), set(), set()
    for row in data["items"]:
        if not (
            isinstance(row, dict)
            and row.keys() == fields
            and revision(row["id"])
            and valid_environment(row["environment"])
            and string(row["job_id"], MAX_KEY)
            and JOB_KEY.fullmatch(row["job_id"])
            and string(row["matrix_key"], 128)
        ):
            return False
        job = row["job_id"], row["matrix_key"]
        if row["id"] in gates or job in jobs:
            return False
        gates.add(row["id"])
        jobs.add(job)
        names.add(row["environment"].lower())
        if decision:
            if row["status"] not in (decision, "expired", "invalidated", *TERMINAL_JOB_STATUSES):
                return False
        elif not (
            string(row["job_name"])
            and row["job_name"]
            and type(row["current_user_can_approve"]) is bool
            and instant(row["wait_timer_ends_at"]) <= instant(row["expires_at"])
        ):
            return False
    return not decision or (
        gates == set(map(int, args.gate)) and names == set(map(str.lower, args.environment))
    )


def warning(args):
    verb = "Approve" if args.action == "actions_review_approve" else "Reject"
    return (
        f"{verb} gates {', '.join(args.gate)} for {', '.join(args.environment)}"
        f" in repository {args.id}, run {args.run}."
    )


def human(args, data):
    pending = args.action == "actions_review_pending"
    heading = "Pending reviews" if pending else "Review receipt"
    lines = [f"{heading} for run {args.run}, attempt {data['attempt']}."]
    if not data["items"]:
        lines.append("No gates await review.")
    for row in data["items"]:
        label = f"Gate {row['id']}  {row['environment']}  job key {row['job_id']}"
        if row["matrix_key"]:
            label += "  matrix " + json.dumps(row["matrix_key"])
        if pending:
            eligible = "yes" if row["current_user_can_approve"] else "no"
            lines.append(f"{label}  name {json.dumps(row['job_name'])}")
            lines.append(
                f"  Timer ends {row['wait_timer_ends_at']}  expires {row['expires_at']}"
                f"  eligible to review: {eligible}"
            )
        else:
            lines.append(f"{label}  {row['status']}")
    if not pending:
        lines.append("A replay can describe an earlier attempt.")
        if any(row["status"] == "approved" for row in data["items"]):
            lines.append(
                "Approved jobs may still wait for a timer. Approval does not confirm deployment."
            )
    return "\n".join(lines)
