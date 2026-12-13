"""Workflow definitions, runner responses and terminal output."""

import json
import re
import uuid

from gp_response import (
    branch_name,
    check_name,
    file_metadata,
    items,
    ordered,
    page,
    page_lines,
    positive,
    safe,
    sha1,
    shell_argument,
    slug,
    timestamp,
    tip_lines,
)

DEFINITION_LIMIT = 16 * 1024
LOG_LIMIT = 256 * 1024
TRIGGERS = ("manual", "external", "branch", "pull", "schedule")
REASONS = {
    "waiting": (None,),
    "running": (None,),
    "cancelling": (None,),
    "recovery_required": ("recovery_required",),
    "success": (None,),
    "failed": (
        "interrupted",
        "exit",
        "timeout",
        "output_limit",
        "isolation",
        "export",
        "artifact_invalid",
        "artifact_quota",
        "artifact_audience",
    ),
    "cancelled": ("cancelled",),
    "stale": ("source_changed",),
    "blocked": ("permission_changed", "workflow_changed"),
}
STATUSES = tuple(REASONS)
TERMINAL = ("success", "failed", "cancelled", "stale", "blocked")
RUN_FIELDS = {
    "id",
    "workflow_id",
    "name",
    "version",
    "trigger",
    "actor",
    "ref",
    "oid",
    "number",
    "generation",
    "base_oid",
    "retry_of",
    "status",
    "reason",
    "created_at",
    "started_at",
    "finished_at",
}


def handles(action):
    return action.startswith(("workflow_", "run_")) or action in (
        "runner_checks",
        "pr_run",
        "dispatch_tokens",
    )


def filters(args):
    return {
        key: getattr(args, key)
        for key in ("name", "trigger", "status", "ref")
        if getattr(args, key) is not None
    }


def fits(value):
    return (
        len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
        <= DEFINITION_LIMIT
    )


def artifact(value):
    if not isinstance(value, dict) or not isinstance(value.get("filename"), str):
        return False
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}(?<![.])", value["filename"]):
        return False
    return (
        value.keys() == {"filename"}
        or value.keys() == {"filename", "restricted"}
        and value["restricted"] is True
        or value.keys() == {"filename", "space", "version"}
        and isinstance(value["space"], str)
        and re.fullmatch("[a-f0-9]{32}", value["space"])
        and type(value["version"]) is int
        and 0 < value["version"] < 2**53
    )


def command(step):
    return (
        isinstance(step, dict)
        and step.keys() - {"artifact"} == {"name", "argv", "seconds"}
        and ("artifact" not in step or artifact(step["artifact"]))
        and check_name(step["name"])
        and type(step["seconds"]) is int
        and 1 <= step["seconds"] <= 60
        and items(
            step["argv"],
            lambda arg: isinstance(arg, str) and "\0" not in arg and len(arg.encode()) <= 512,
            limit=32,
        )
        and bool(step["argv"])
        and step["argv"][0].startswith("/usr/bin/")
        and all(part not in ("", ".", "..") for part in step["argv"][0].split("/")[1:])
    )


def steps(rows, *, reusable=False):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
        return False
    names = set()
    seconds = 0
    for step in rows:
        if reusable and isinstance(step, dict) and step.keys() == {"uses"}:
            if not positive(step["uses"]):
                return False
        else:
            if not command(step) or step["name"] in names:
                return False
            names.add(step["name"])
            seconds += step["seconds"]
    return seconds <= 120 and fits(rows)


def definition(value):
    return (
        isinstance(value, dict)
        and value.keys() == {"branch", "triggers", "interval", "steps"}
        and branch_name(value["branch"])
        and items(value["triggers"], lambda t: t in TRIGGERS, limit=len(TRIGGERS))
        and len(set(value["triggers"])) == len(value["triggers"])
        and type(value["interval"]) is int
        and (
            5 <= value["interval"] <= 10080
            if "schedule" in value["triggers"]
            else value["interval"] == 0
        )
        and steps(value["steps"], reusable=True)
        and fits(value)
    )


def expanded(definition, rows):
    if not steps(rows):
        return False
    # Each inclusion occupies at least one slot. Unique command names make
    # the next explicit command an unambiguous end to the expansion.
    index = 0
    after_include = False
    for step in definition["steps"]:
        if "uses" in step:
            after_include = True
        else:
            if after_include:
                while index < len(rows) and rows[index] != step:
                    index += 1
            if index >= len(rows) or rows[index] != step:
                return False
            after_include = False
        index += 1
    return index == len(rows) or (after_include and index < len(rows))


def workflow(row, *, latest=False):
    if not (
        isinstance(row, dict)
        and row.keys()
        == {
            "id",
            "name",
            "version",
            "enabled",
            "author",
            "created_at",
            "definition",
            "expanded",
            "next_at",
        }
        and positive(row["id"])
        and check_name(row["name"])
        and positive(row["version"])
        and type(row["enabled"]) is bool
        and slug(row["author"])
        and timestamp(row["created_at"])
        and definition(row["definition"])
        and expanded(row["definition"], row["expanded"])
    ):
        return False
    scheduled = row["enabled"] and "schedule" in row["definition"]["triggers"]
    if row["next_at"] is None:
        return not (latest and scheduled)
    return scheduled and timestamp(row["next_at"])


def step_result(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "status", "duration_ms", "exit_code"}
        and check_name(row["name"])
        and row["status"] in ("waiting", "running", "success", "failed", "cancelled", "skipped")
        and (
            row["duration_ms"] is None
            or type(row["duration_ms"]) is int
            and row["duration_ms"] >= 0
        )
        and (row["exit_code"] is None or type(row["exit_code"]) is int)
    )


def run(row, *, detail=False):
    if not (
        isinstance(row, dict)
        and row.keys() == (RUN_FIELDS | {"steps"} if detail else RUN_FIELDS)
        and all(positive(row[key]) for key in ("id", "workflow_id", "version"))
        and check_name(row["name"])
        and row["trigger"] in TRIGGERS
        and slug(row["actor"])
        and branch_name(row["ref"], 4096 if row["trigger"] == "pull" else 255)
        and sha1(row["oid"])
        and row["status"] in STATUSES
        and row["reason"] in REASONS[row["status"]]
        and timestamp(row["created_at"])
        and (row["started_at"] is None or timestamp(row["started_at"]))
        and (
            timestamp(row["finished_at"])
            if row["status"] in TERMINAL
            else row["finished_at"] is None
        )
    ):
        return False
    if row["trigger"] == "pull":
        if not (positive(row["number"]) and positive(row["generation"]) and sha1(row["base_oid"])):
            return False
    elif any(row[key] is not None for key in ("number", "generation", "base_oid")):
        return False
    if row["retry_of"] is not None and not (
        positive(row["retry_of"])
        and row["retry_of"] < row["id"]
        and row["trigger"] in ("manual", "pull")
    ):
        return False
    if row["status"] == "waiting" and row["started_at"] is not None:
        return False
    if row["status"] in ("running", "cancelling", "success") and row["started_at"] is None:
        return False
    return not detail or (
        items(row["steps"], step_result, limit=8)
        and bool(row["steps"])
        and len({s["name"] for s in row["steps"]}) == len(row["steps"])
    )


def log(data):
    if not (
        data.keys() == {"chunks", "truncated", "expired"}
        and type(data["expired"]) is bool
        and type(data["truncated"]) is bool
        and isinstance(data["chunks"], list)
        and len(data["chunks"]) <= 8
        and not (data["expired"] and data["chunks"])
    ):
        return False
    seen = set()
    size = 0
    for chunk in data["chunks"]:
        if not (
            isinstance(chunk, dict)
            and chunk.keys() == {"step", "text"}
            and check_name(chunk["step"])
            and chunk["step"] not in seen
            and isinstance(chunk["text"], str)
        ):
            return False
        seen.add(chunk["step"])
        # One malformed byte can decode to a three-byte replacement character.
        size += len(chunk["text"].encode()) - 2 * chunk["text"].count("\ufffd")
    return size <= LOG_LIMIT


def runner_check(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "workflow_id", "enabled", "run_id", "status"}
        and check_name(row["name"])
        and positive(row["workflow_id"])
        and type(row["enabled"]) is bool
        and (
            row["status"] is None
            if row["run_id"] is None
            else positive(row["run_id"]) and row["status"] in STATUSES
        )
    )


def dispatch_token(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "repo_id", "workflow_id", "issuance_id"}
        and all(positive(row[key]) for key in ("id", "repo_id", "workflow_id"))
        and isinstance(row["issuance_id"], str)
        and str(uuid.UUID(row["issuance_id"])) == row["issuance_id"]
    )


def artifact_metadata(row):
    extra = {"step", "audience", "expires_at"}
    return (
        isinstance(row, dict)
        and extra <= row.keys()
        and file_metadata({k: v for k, v in row.items() if k not in extra})
        and row["size"] <= 8 * 1024**2
        and row["media"] == "other"
        and row["audience"] in ("members", "space")
        and check_name(row["step"])
        and timestamp(row["expires_at"])
        and row["removed_at"] in (None, row["expires_at"])
    )


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        match args.action:
            case "workflow_list":
                return (
                    data.keys() == {"items"}
                    and ordered(data["items"], "name", lambda row: workflow(row, latest=True))
                    and len({row["id"] for row in data["items"]}) == len(data["items"]) <= 32
                )
            case "workflow_show":
                return workflow(data) and data["id"] == args.workflow
            case "workflow_history":
                if not page(data, args.before, workflow):
                    return False
                rows = data["items"]
                return all(
                    a["name"] == b["name"] and a["version"] > b["version"] and b["next_at"] is None
                    for a, b in zip(rows, rows[1:], strict=False)
                )
            case "workflow_validate":
                return data.keys() == {"expanded"} and expanded(args.definition, data["expanded"])
            case (
                "workflow_publish"
                | "workflow_disable"
                | "workflow_dispatch"
                | "pr_run"
                | "run_rerun"
            ):
                return data.keys() == {"id"} and positive(data["id"])
            case "workflow_require" | "run_cancel":
                return data.keys() == {"ok"} and data["ok"] is True
            case "workflow_requirements":
                return (
                    data.keys() == {"branch", "version", "workflows"}
                    and data["branch"] == args.branch
                    and type(data["version"]) is int
                    and 0 <= data["version"] < 10**18
                    and items(data["workflows"], check_name, limit=16)
                    and data["workflows"] == sorted(set(data["workflows"]))
                )
            case "run_list":
                expected = filters(args)
                return page(
                    data, args.before, lambda row: run(row) and expected.items() <= row.items()
                )
            case "run_artifacts":
                return data.keys() == {"items"} and items(data["items"], artifact_metadata, limit=8)
            case "run_download":
                return artifact_metadata(data) and data["id"] == args.file_id
            case "run_show":
                return run(data, detail=True) and data["id"] == args.run
            case "run_logs":
                return log(data)
            case "runner_checks":
                revision = data["revision"]
                return (
                    data.keys() == {"generation", "revision", "items"}
                    and positive(data["generation"])
                    and ordered(data["items"], "name", runner_check)
                    and len(data["items"]) <= 16
                    and (
                        all(row["run_id"] is None for row in data["items"])
                        if revision is None
                        else isinstance(revision, dict)
                        and revision.keys() == {"base_oid", "head_oid", "merge_base_oid"}
                        and all(map(sha1, revision.values()))
                    )
                )
            case "dispatch_tokens":
                return page(data, args.before, dispatch_token)
    except (KeyError, TypeError, ValueError):
        return False
    return False


def workflow_block(definition, commands):
    triggers = ", ".join(definition["triggers"]) or "reusable only"
    budget = sum(step["seconds"] for step in commands)
    lines = [
        f"Target {safe(definition['branch'])}  triggers {triggers}  budget {budget}s",
    ]
    if {"branch", "pull"} & set(definition["triggers"]):
        lines.append("Scans observe current tips and may miss intermediate changes.")
    if definition["interval"]:
        lines.append(f"Schedule every {definition['interval']} minutes UTC")
    if any("uses" in step for step in definition["steps"]):
        lines.append(
            "Definition order  "
            + ", ".join(
                step["name"] if "name" in step else f"uses {step['uses']}"
                for step in definition["steps"]
            )
        )
    for step in commands:
        lines.append(f"{step['name']}  {step['seconds']}s  {json.dumps(step['argv'])}")
        if "artifact" in step:
            lines.append("  Private artifact " + json.dumps(step["artifact"]))
    return "\n".join(lines)


def workflow_line(row):
    enabled = "enabled" if row["enabled"] else "disabled or blocked"
    heading = (
        f"Workflow {row['id']}  {row['name']}  version {row['version']}  {enabled}"
        f"  by {row['author']}  {row['created_at']}"
    )
    if row["next_at"]:
        heading += f"  next {row['next_at']}"
    return heading + "\n" + workflow_block(row["definition"], row["expanded"])


def run_block(row):
    status = row["status"]
    if row["reason"] and row["reason"] != status:
        status += f" ({row['reason']})"
    lines = [
        f"Run {row['id']}  {status}  {row['name']}  version {row['version']}  workflow {row['workflow_id']}",
        f"{row['trigger']}  by {row['actor']}  {safe(row['ref'])}  {row['oid']}",
    ]
    if row["number"]:
        lines.append(f"PR #{row['number']}  generation {row['generation']}  base {row['base_oid']}")
    if row["retry_of"]:
        lines.append(f"Rerun of {row['retry_of']}")
    lines.append(
        "  ".join(
            f"{key} {row[key]}" for key in ("created_at", "started_at", "finished_at") if row[key]
        )
    )
    for step in row.get("steps", []):
        line = f"{step['name']}  {step['status']}"
        if step["duration_ms"] is not None:
            line += f"  {step['duration_ms']} ms"
        if step["exit_code"] is not None:
            line += f"  exit {step['exit_code']}"
        lines.append(line)
    if row["status"] == "recovery_required":
        lines.append("Contact the operator to reconcile this run.")
    elif row["status"] == "cancelling":
        lines.append("Cancellation pending until the worker stops.")
    return "\n".join(lines)


def matching_lines(text, query):
    # Count LF only. Other line separators are untrusted log text.
    start = line = 0
    span = query.count("\n") + (not query.endswith("\n"))
    while (index := text.find(query, start)) != -1:
        line += text.count("\n", start, index)
        yield line, line + span
        line += text[index] == "\n"
        start = index + 1


def log_block(args, data, origin):
    if data["expired"]:
        return "Log expired."
    if not data["chunks"]:
        return "No published output. Logs may still be pending."
    output = []
    for chunk in data["chunks"]:
        step = chunk["step"]
        if args.step and step != args.step:
            continue
        text = chunk["text"]
        lines = text.split("\n")
        if not lines[-1]:
            lines.pop()
        selected = bytearray(len(lines))
        if args.find:
            for start, end in matching_lines(text, args.find):
                selected[start:end] = b"\x01" * (end - start)
        for index, line in enumerate(lines):
            if args.find and not any(
                selected[max(0, index - args.context) : index + args.context + 1]
            ):
                continue
            number = index + 1
            link = f"{origin}/repos/{args.id}/runs/{args.run}#step-{step}-L{number}"
            prefix = f"> {link}" if selected[index] else f"  {step}:{number}"
            output.append(f"{prefix}  {safe(line)}")
    if not output:
        output.append("No matches." if args.find else "No output for the selected steps.")
    if data["truncated"]:
        output.append("Log truncated.")
    return "\n".join(output)


def runner_block(args, data):
    lines = [f"PR #{args.number}  generation {data['generation']}"]
    if revision := data["revision"]:
        lines.extend([tip_lines(revision), f"merge_base_oid  {revision['merge_base_oid']}"])
    else:
        lines.append("Current comparison unavailable.")
    if not data["items"]:
        lines.append("No required runner checks.")
    for row in data["items"]:
        state = "enabled" if row["enabled"] else "disabled or incompatible"
        result = (
            f"{row['status']}  gp run show {args.id} {row['run_id']}"
            if row["run_id"]
            else "no applicable run"
        )
        lines.append(f"{row['name']}  workflow {row['workflow_id']}  {state}  {result}")
    return "\n".join(lines)


def human(args, data, origin):
    match args.action:
        case "workflow_list":
            return "\n".join(map(workflow_line, data["items"])) or "No workflows."
        case "workflow_show":
            return workflow_line(data)
        case "workflow_history":
            return page_lines(
                data, workflow_line, f"workflow history {args.id} {args.workflow}", "No revisions."
            )
        case "workflow_validate":
            return workflow_block(args.definition, data["expanded"])
        case "workflow_publish" | "workflow_disable":
            return f"Workflow revision ID: {data['id']}"
        case "workflow_dispatch" | "pr_run" | "run_rerun":
            return f"Run accepted. Run ID: {data['id']}"
        case "workflow_requirements":
            names = ", ".join(data["workflows"]) or "none"
            return f"{safe(data['branch'])}  version {data['version']}  required workflows {names}"
        case "workflow_require":
            return f"Request acknowledged. Refresh with gp workflow requirements {args.id} --branch={shell_argument(args.branch)}."
        case "run_list":
            command = f"run list {args.id}"
            for key, value in filters(args).items():
                command += f" --{key}={shell_argument(value)}"
            return page_lines(data, run_block, command, "No runs.")
        case "run_artifacts":
            return (
                "\n".join(
                    f"#{item['id']}  {safe(item['filename'])}  {item['size']} bytes  {item['audience']}  "
                    f"{'expired' if item['removed_at'] else 'expires'} {item['expires_at']}  SHA-256 {item['sha256']}"
                    for item in data["items"]
                )
                or "No artifacts available."
            )
        case "run_download":
            return f"Saved {safe(data['filename'])}  SHA-256 {data['sha256']}"
        case "run_show":
            return run_block(data)
        case "run_logs":
            return log_block(args, data, origin)
        case "run_cancel":
            return f"Cancellation requested. Confirm the final status with gp run show {args.id} {args.run}."
        case "runner_checks":
            return runner_block(args, data)
        case "dispatch_tokens":
            return page_lines(
                data,
                lambda row: (
                    f"{row['id']}  repo {row['repo_id']}  workflow {row['workflow_id']}  issuance_id {row['issuance_id']}"
                ),
                "auth dispatch-tokens",
                "No active dispatch tokens.",
            )
