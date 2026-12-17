"""Read member-visible deployment history from hosting/actions/deployments.py."""

import re
from datetime import datetime
from urllib.parse import urlencode, urlsplit

from gp_actions_environments import receiver_name
from gp_actions_inspect import clip, string
from gp_actions_runs import sha256
from gp_actions_variables import revision, valid_environment
from gp_response import command, page, positive, sha1, slug, text
from gp_transfer import UsageError

SUMMARY = {
    "id",
    "environment",
    "revision",
    "run_id",
    "attempt_number",
    "job_id",
    "job",
    "matrix_key",
    "sha",
    "ref",
    "actor",
    "reviewer",
    "decided_at",
    "url",
    "digest",
    "created_at",
    "state",
    "receiver_state",
}
JOB_STATES = ("error", "failure", "inactive", "in_progress", "queued", "pending", "success")
SETTLED = {"accepted": "success", "rejected": "failure", "stopped": "error"}
RECEIVER_STATES = ("pending", "sending", "unresolved", *SETTLED)
ATTEMPT_LIMIT = 4
STATUSES_SHOWN = 40


def endpoint(args, root):
    path = root + "/deployments"
    if args.action == "actions_deployment_show":
        return f"{path}/{args.deployment}", None
    query = {}
    if args.environment is not None:
        if not valid_environment(args.environment):
            raise UsageError("Use a valid Actions environment name.")
        query["environment"] = args.environment
    if args.before:
        query["before"] = args.before
    return (path + "?" + urlencode(query) if query else path), None


def instant(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z", value
    ):
        raise ValueError("Invalid deployment timestamp")
    return datetime.fromisoformat(value)


def url(value):
    if value == "":
        return True
    if not string(value, 512) or re.search(r"[\x00-\x20\x7f]", value):
        return False
    return (value.startswith("https://") and bool(urlsplit(value).hostname)) or (
        re.match(r"http://(?:localhost|127\.0\.0\.1)(?:$|[:/])", value)
        and urlsplit(value).hostname in ("localhost", "127.0.0.1")
    )


def summary(row, *, detail=False):
    fields = SUMMARY | {"comment", "statuses", "request"} if detail else SUMMARY
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and all(positive(row[key]) for key in ("id", "run_id", "job_id", "attempt_number"))
        and revision(row["revision"])
        and valid_environment(row["environment"])
        and string(row["job"])
        and row["job"].strip()
        and string(row["matrix_key"])
        and string(row["ref"])
        and sha1(row["sha"])
        and sha256(row["digest"])
        and url(row["url"])
        and slug(row["actor"])
        and instant(row["created_at"])
        and (
            (row["reviewer"] is None and row["decided_at"] is None)
            or (slug(row["reviewer"]) and instant(row["decided_at"]) >= instant(row["created_at"]))
        )
        and row["state"] in ("waiting", *JOB_STATES)
        and row["receiver_state"] in (None, *RECEIVER_STATES)
    )


def transmission(outcome, code):
    if code is None:
        return outcome in ("sending", "timeout", "transport", "interrupted")
    if type(code) is not int or not 200 <= code <= 599:
        return False
    if code < 300:
        return outcome == "accepted"
    if 400 <= code < 500 and code not in (408, 429):
        return outcome == "rejected"
    return outcome == "uncertain"


def ledger(outcome, code):
    if code is None:
        return outcome in ("timeout", "transport")
    if type(code) is not int or not 200 <= code <= 599:
        return False
    if code == 200:
        return outcome in ("accepted", "rejected", "invalid")
    return outcome == ("absent" if code == 404 else "uncertain")


def attempt(row, number, previous):
    if not isinstance(row, dict) or row.keys() != {
        "number",
        "started_at",
        "finished_at",
        "outcome",
        "http_status",
        "checks",
        "checked_at",
        "check_outcome",
        "check_status",
    }:
        return False
    outcome, checks = row["outcome"], row["checks"]
    if not (
        positive(row["number"])
        and row["number"] == number
        and instant(row["started_at"]) >= instant(previous)
        and transmission(outcome, row["http_status"])
        and type(checks) is int
        and checks >= 0
    ):
        return False
    if outcome == "sending":
        if row["finished_at"] is not None:
            return False
    elif instant(row["finished_at"]) < instant(row["started_at"]):
        return False
    if not checks:
        return all(row[key] is None for key in ("checked_at", "check_outcome", "check_status"))
    return (
        outcome not in ("sending", "accepted", "rejected")
        and instant(row["checked_at"]) >= instant(row["finished_at"])
        and ledger(row["check_outcome"], row["check_status"])
    )


def request(row, state):
    if not isinstance(row, dict) or row.keys() != {
        "receiver",
        "state",
        "reason",
        "attempt_count",
        "attempt_limit",
        "created_at",
        "resolved_at",
        "resolvable",
        "resolution",
        "attempts",
    }:
        return False
    count, attempts = row["attempt_count"], row["attempts"]
    resolution, resolved = row["resolution"], row["resolved_at"]
    if not (
        receiver_name(row["receiver"])
        and state == row["state"]
        and isinstance(row["reason"], str)
        and re.fullmatch(r"[a-z_]{0,64}", row["reason"])
        and bool(row["reason"]) == (state == "stopped")
        and row["attempt_limit"] == ATTEMPT_LIMIT
        and isinstance(attempts, list)
        and type(count) is int
        and count == len(attempts) <= ATTEMPT_LIMIT
        and row["resolvable"] is (state == "unresolved" and count == ATTEMPT_LIMIT)
        and (resolved is not None) == (state in SETTLED)
    ):
        return False
    previous = row["created_at"]
    for number, item in enumerate(attempts, 1):
        if not attempt(item, number, previous):
            return False
        if number < count and item["check_outcome"] != "absent":
            return False
        previous = item["checked_at"] or item["finished_at"] or item["started_at"]
    if resolved is not None and instant(resolved) < instant(previous):
        return False
    if not attempts:
        return resolution is None and state in ("pending", "stopped")
    last = attempts[-1]
    answer = last["check_outcome"] or last["outcome"]
    if answer in ("accepted", "rejected"):
        return resolution is None and state == answer and resolved == previous
    if answer == "sending":
        return resolution is None and state == "sending"
    if resolution is None:
        return state == "unresolved" or (state == "stopped" and answer == "absent")
    return (
        count == ATTEMPT_LIMIT
        and state in ("accepted", "rejected")
        and isinstance(resolution, dict)
        and resolution.keys() == {"actor", "comment", "created_at", "state"}
        and slug(resolution["actor"])
        and text(resolution["comment"], 1000)
        and resolution["state"] == state
        and resolution["created_at"] == resolved
    )


def history(row):
    statuses = row["statuses"]
    if not isinstance(statuses, list) or not statuses:
        return False
    server, events = [], []
    previous = instant(row["created_at"])
    for item in statuses:
        if not isinstance(item, dict) or item.keys() != {
            "state",
            "source",
            "created_at",
            "description",
            "environment_url",
            "log_url",
        }:
            return False
        # Django truncates microseconds. Keep the server's order within each millisecond.
        current = instant(item["created_at"])
        if current < previous:
            return False
        previous = current
        source, state = item["source"], item["state"]
        description = item["description"]
        if source == "job":
            # Compatibility reports may include NUL. Escape only for terminal display.
            if not (
                state in JOB_STATES
                and item["environment_url"] == ""
                and url(item["log_url"])
                and isinstance(description, str)
                and not re.search(r"[\ud800-\udfff]", description)
            ):
                return False
            continue
        if not string(description) or item["log_url"] != "":
            return False
        if source == "server" and state in (
            "waiting",
            "queued",
            "in_progress",
            "inactive",
            "success",
            "failure",
            "error",
        ):
            server.append(item)
        elif source == "receiver" and item["environment_url"] == "":
            events.append((state, item["created_at"]))
        else:
            return False
    if not (
        statuses[0]["source"] == "server"
        and statuses[0]["created_at"] == row["created_at"]
        and statuses[-1]["state"] == row["state"]
        and re.fullmatch(
            r"(?:waiting(?: queued)?|queued)(?: in_progress)?(?: success(?: inactive)?| failure| error)?",
            " ".join(item["state"] for item in server),
        )
    ):
        return False
    outcome = job_result(server)
    if (outcome is None and row["url"]) or any(
        item["environment_url"] != (row["url"] if item is outcome else "") for item in server
    ):
        return False
    delivery, state = row["request"], row["receiver_state"]
    if delivery is None:
        return state is None and not events
    if not (
        state is not None
        and request(delivery, state)
        and outcome
        and outcome["state"] == "success"
        and instant(delivery["created_at"]) >= instant(outcome["created_at"])
    ):
        return False
    expected = [("pending", delivery["created_at"])]
    if state in SETTLED:
        expected.append((SETTLED[state], delivery["resolved_at"]))
    if server[-1]["state"] == "inactive" and (
        state != "accepted" or instant(server[-1]["created_at"]) < instant(delivery["resolved_at"])
    ):
        return False
    return events == expected


def job_result(statuses):
    for item in statuses:
        if item["source"] == "server" and item["state"] in ("success", "failure", "error"):
            return item
    return None


def validate(args, data):
    if args.action == "actions_deployment_list":
        return page(
            data,
            args.before,
            lambda item: (
                summary(item)
                and (
                    args.environment is None
                    or item["environment"].lower() == args.environment.lower()
                )
            ),
        )
    return (
        summary(data, detail=True)
        and data["id"] == args.deployment
        and string(data["comment"], 1000)
        and (data["reviewer"] is not None or not data["comment"])
        and history(data)
    )


def heading(row):
    return (
        f"Deployment {row['id']}  {row['state']}  {row['environment']} version {row['revision']}"
        f"  {row['created_at']}\n"
        f"  Run {row['run_id']} attempt {row['attempt_number']}  Job {clip(row['job'], 100)}"
        f"  Job row {row['job_id']}  Matrix {clip(row['matrix_key'], 100) or '-'}\n"
        f"  Actor {row['actor']}  Reviewer {row['reviewer'] or '-'}  Decided {row['decided_at'] or '-'}"
        f"  Receiver state {row['receiver_state'] or '-'}\n"
        f"  Commit {row['sha']}  Ref {clip(row['ref'], 160) or '-'}\n"
        f"  Approval digest {row['digest']}  URL {clip(row['url'], 240) or '-'}"
    )


def delivery_lines(row):
    if row is None:
        return ["Receiver request: none"]
    lines = [
        f"Receiver {row['receiver']}: {row['state']}  Reason {row['reason'] or '-'}"
        f"  Created {row['created_at']}  Resolved {row['resolved_at'] or '-'}",
        f"Attempts {row['attempt_count']}/{row['attempt_limit']}"
        f"  Administrator can resolve: {'yes' if row['resolvable'] else 'no'}",
    ]
    for item in row["attempts"]:
        lines.append(
            f"  Attempt {item['number']}: {item['outcome']}  HTTP {item['http_status'] or '-'}"
            f"  Started {item['started_at']}  Finished {item['finished_at'] or '-'}\n"
            f"    Ledger checks {item['checks']}  Latest {item['check_outcome'] or '-'}"
            f"  HTTP {item['check_status'] or '-'}  Checked {item['checked_at'] or '-'}"
        )
    if resolution := row["resolution"]:
        lines.append(
            f"Administrator resolution: {resolution['state']} by {resolution['actor']}"
            f" at {resolution['created_at']}  Comment: {clip(resolution['comment'], 240)}"
        )
    return lines


def human(args, data):
    note = "Use gp --json for complete text and history."
    if args.action == "actions_deployment_list":
        if not data["items"]:
            return "No deployments."
        lines = [heading(row) for row in data["items"]]
        if data["next"] is not None:
            more = command(args, f"actions deployment list {args.id}")
            if args.environment:
                more += f" --environment={args.environment}"
            lines.append(f"Next page: {more} --before {data['next']}")
        return "\n".join([*lines, note])
    result = job_result(data["statuses"])
    lines = [
        heading(data),
        f"Review comment: {clip(data['comment'], 240) or '-'}",
        f"Job outcome (server): {result['state'] if result else '-'}",
        *delivery_lines(data["request"]),
        "Status history (oldest first):",
    ]
    statuses = data["statuses"]
    if len(statuses) > STATUSES_SHOWN:
        lines.append(f"  {len(statuses) - STATUSES_SHOWN} earlier statuses omitted")
    labels = {"job": "Job report", "server": "Server", "receiver": "Receiver"}
    for item in statuses[-STATUSES_SHOWN:]:
        lines.append(
            f"  {item['created_at']}  {labels[item['source']]}: {item['state']}"
            f"  {clip(item['description'], 240)}"
            f"  Environment URL {clip(item['environment_url'], 240) or '-'}"
            f"  Log URL {clip(item['log_url'], 240) or '-'}"
        )
    return "\n".join([*lines, note])
