"""Read-only views of the YAML Actions manifest, approved workflow policies and required jobs.

These commands never write and never fall back to native `gp workflow` automation. Response
checks follow backend/hosting/actions/{manifest,definitions,views,requirements}.py exactly.
"""

import re
from urllib.parse import urlencode

from gp_response import page, page_lines, positive, safe, sha1, slug, text, timestamp

SCHEMA = "git-platform/actions-compatibility"
PIN_KINDS = {
    "local_action": "repository",
    "local_workflow": "repository",
    "remote_action": "reviewed_pin",
}
POLICY_FIELDS = {
    "id",
    "path",
    "version",
    "enabled",
    "executable",
    "author",
    "created_at",
    "source_commit",
    "root_sha256",
    "graph_sha256",
    "approval_fingerprint",
    "triggers",
    "runner_pools",
    "max_permissions",
    "limits",
    "engine_revision",
    "files",
}
FILE_FIELDS = {"file", "sha256", "bytes"}
FILE_DIGESTS = {"tree_sha256", "content_tree_sha256"}
# Mirrors requirements.WORKFLOW_PATH and JOB_KEY on the server.
WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/\\$@\0]+\.(?:yml|yaml)")
JOB_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:/[A-Za-z_][A-Za-z0-9_-]*)*")
CONDITIONS_SHOWN = 240
EXECUTION_NOTE = (
    "An enabled policy records approval only. Whether a worker can run it depends on the"
    " installation (gp actions manifest) and an enrolled runner pool."
)


def endpoint(args):
    if args.action == "actions_manifest":
        return "/api/v1/actions/manifest", None
    root = f"/api/v1/repos/{args.id}/actions"
    match args.action:
        case "actions_list":
            return root, None
        case "actions_show":
            return f"{root}/{args.policy}", None
        case "actions_history":
            path = f"{root}/{args.policy}/history"
            return (path + "?" + urlencode({"before": args.before}) if args.before else path), None
        case "actions_requirements":
            return f"{root}/required_jobs?" + urlencode({"branch": args.branch}), None
    raise ValueError(args.action)


def sha256(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def object_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value))


def token(value, limit=64):
    return isinstance(value, str) and bool(
        re.fullmatch(rf"[a-z0-9][a-z0-9_.-]{{0,{limit - 1}}}", value)
    )


def workflow_path(value):
    return isinstance(value, str) and len(value) <= 255 and bool(WORKFLOW_PATH.fullmatch(value))


def strings(values, limit, size=255):
    return (
        isinstance(values, list)
        and len(values) <= limit
        and all(text(value, size) for value in values)
        and len(set(values)) == len(values)
    )


def mapping(value, check, limit=64):
    return (
        isinstance(value, dict)
        and len(value) <= limit
        and all(text(key, 64) and check(item) for key, item in value.items())
    )


def count(value):
    return type(value) is int and 0 <= value < 2**53


def policy_file(row):
    return (
        isinstance(row, dict)
        and FILE_FIELDS <= row.keys() <= FILE_FIELDS | FILE_DIGESTS | {"tree_oid"}
        and ("tree_oid" not in row or sha1(row["tree_oid"]))
        and text(row["file"], 255)
        and sha256(row["sha256"])
        and count(row["bytes"])
        and all(sha256(row[key]) for key in row.keys() & FILE_DIGESTS)
    )


def pin(row):
    if not (
        isinstance(row, dict)
        and row.keys()
        == {
            "call_path",
            "kind",
            "requested_ref",
            "resolved_ref",
            "content_sha256",
            "source_authority",
        }
        and row["kind"] in PIN_KINDS
        and PIN_KINDS[row["kind"]] == row["source_authority"]
        and all(text(row[key], 255) for key in ("call_path", "requested_ref", "resolved_ref"))
    ):
        return False
    if row["kind"] == "remote_action":
        return (
            row["call_path"] == "remote:" + row["requested_ref"]
            and object_id(row["resolved_ref"])
            and (row["content_sha256"] == "" or sha256(row["content_sha256"]))
        )
    return (
        row["requested_ref"] == "./" + row["resolved_ref"]
        and row["call_path"] == row["resolved_ref"]
        and sha256(row["content_sha256"])
    )


def policy(row, *, pins):
    if not (
        isinstance(row, dict)
        and row.keys() == (POLICY_FIELDS | {"pins"} if pins else POLICY_FIELDS)
        and positive(row["id"])
        and workflow_path(row["path"])
        and positive(row["version"])
        and type(row["enabled"]) is bool
        # The server always reports false; approval never implies execution.
        and row["executable"] is False
        and slug(row["author"])
        and timestamp(row["created_at"])
        and sha1(row["source_commit"])
        and all(sha256(row[key]) for key in ("root_sha256", "graph_sha256", "approval_fingerprint"))
        and strings(row["triggers"], 64, 64)
        and strings(row["runner_pools"], 64)
        and mapping(row["max_permissions"], lambda value: text(value, 16))
        and mapping(row["limits"], count)
        and text(row["engine_revision"], 64)
        and isinstance(row["files"], list)
        and 1 <= len(row["files"]) <= 256
        and all(map(policy_file, row["files"]))
        and len({f["file"] for f in row["files"]}) == len(row["files"])
    ):
        return False
    if not pins:
        return True
    keys = [
        (p.get("call_path"), p.get("requested_ref")) for p in row["pins"] if isinstance(p, dict)
    ]
    return (
        isinstance(row["pins"], list)
        and len(row["pins"]) <= 256
        and all(map(pin, row["pins"]))
        and keys == sorted(set(keys))
    )


def reviewed_pin(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"ref", "repository", "tag", "commit", "license", "status", "note"}
        and all(text(row[key], 255) for key in ("ref", "repository", "tag", "license"))
        and object_id(row["commit"])
        and token(row["status"])
        and text(row["note"], 1000)
    )


def capability(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "area", "status", "conditions", "evidence", "target_milestone"}
        and token(row["id"], 128)
        and token(row["area"])
        and token(row["status"])
        and text(row["conditions"], 8000)
        and (row["evidence"] is None or text(row["evidence"], 4000))
        and text(row["target_milestone"], 32)
    )


def manifest(data):
    runtime = data["worker_runtime"]
    return (
        data.keys()
        == {
            "schema",
            "schema_version",
            "manifest_version",
            "engine_revision",
            "execution_enabled",
            "redistribution_enabled",
            "license_baseline",
            "worker_runtime",
            "parser_packages",
            "reviewed_action_pins",
            "capabilities",
        }
        and data["schema"] == SCHEMA
        and data["schema_version"] == 1
        and type(data["schema_version"]) is int
        and text(data["manifest_version"], 64)
        and text(data["engine_revision"], 64)
        and type(data["execution_enabled"]) is bool
        and type(data["redistribution_enabled"]) is bool
        and text(data["license_baseline"], 64)
        and isinstance(runtime, dict)
        and runtime.keys() == {"language", "name", "license", "status"}
        and all(text(value, 64) for value in runtime.values())
        and mapping(data["parser_packages"], lambda value: text(value, 64))
        and isinstance(data["reviewed_action_pins"], list)
        and len(data["reviewed_action_pins"]) <= 256
        and all(map(reviewed_pin, data["reviewed_action_pins"]))
        and len({p["ref"] for p in data["reviewed_action_pins"]})
        == len(data["reviewed_action_pins"])
        and isinstance(data["capabilities"], list)
        and len(data["capabilities"]) <= 256
        and all(map(capability, data["capabilities"]))
        and len({c["id"] for c in data["capabilities"]}) == len(data["capabilities"])
    )


def requirement(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"path", "job"}
        and workflow_path(row["path"])
        and isinstance(row["job"], str)
        and len(row["job"]) <= 128
        and bool(JOB_KEY.fullmatch(row["job"]))
    )


def requirements(args, data):
    jobs = data["jobs"]
    if not (
        data.keys() == {"branch", "version", "jobs", "queue"}
        and data["branch"] == args.branch
        and type(data["version"]) is int
        and 0 <= data["version"] < 10**18
        and type(data["queue"]) is bool
        and isinstance(jobs, list)
        and len(jobs) <= 16
        and all(map(requirement, jobs))
    ):
        return False
    keys = [(row["path"], row["job"]) for row in jobs]
    return keys == sorted(set(keys)) and (bool(jobs) or not data["queue"])


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        match args.action:
            case "actions_manifest":
                return manifest(data)
            case "actions_list":
                rows = data["items"]
                return (
                    data.keys() == {"items"}
                    and isinstance(rows, list)
                    and len(rows) <= 1000
                    and all(policy(row, pins=False) for row in rows)
                    and [row["path"] for row in rows] == sorted({row["path"] for row in rows})
                    and len({row["id"] for row in rows}) == len(rows)
                )
            case "actions_show":
                return policy(data, pins=True) and data["id"] == args.policy
            case "actions_history":
                if not page(data, args.before, lambda row: policy(row, pins=True)):
                    return False
                rows = data["items"]
                return all(
                    a["path"] == b["path"] and a["version"] > b["version"]
                    for a, b in zip(rows, rows[1:], strict=False)
                )
            case "actions_requirements":
                return requirements(args, data)
    except (KeyError, TypeError, ValueError):
        return False
    return False


def problem_hint(args, status, code):
    """Extra terminal guidance for a refused Actions read."""
    if status == 404 and code == "not_found":
        if args.action in ("actions_manifest", "actions_list", "actions_requirements"):
            return " This server may not support Actions policies."
        return f" Check the policy ID with gp actions workflow list {args.id}."
    if status == 403 and args.action == "actions_requirements":
        return " Reading required jobs needs repository administration."
    return ""


def state(row):
    return "enabled" if row["enabled"] else "disabled"


def policy_line(row):
    return (
        f"Policy {row['id']}  {safe(row['path'])}  version {row['version']}  {state(row)}"
        f"  commit {row['source_commit']}  by {row['author']}  {row['created_at']}"
    )


def pin_line(row):
    if row["kind"] == "remote_action":
        content = (
            f"  content {row['content_sha256']}"
            if row["content_sha256"]
            else "  content digest not recorded"
        )
        return f"  remote_action  {safe(row['requested_ref'])}  commit {row['resolved_ref']}  reviewed_pin{content}"
    return (
        f"  {row['kind']}  {safe(row['requested_ref'])}  file {safe(row['resolved_ref'])}"
        f"  repository  sha256 {row['content_sha256']}"
    )


def joined(values):
    return ", ".join(map(safe, values)) or "none"


def policy_block(row):
    permissions = ", ".join(
        f"{safe(k)}: {safe(v)}" for k, v in sorted(row["max_permissions"].items())
    )
    limits = ", ".join(f"{safe(k)} {v}" for k, v in sorted(row["limits"].items()))
    lines = [
        policy_line(row),
        f"Approval fingerprint {row['approval_fingerprint']}",
        f"Root sha256 {row['root_sha256']}  graph sha256 {row['graph_sha256']}"
        f"  engine {safe(row['engine_revision'])}",
        f"Triggers {joined(row['triggers'])}",
        f"Runner pools {joined(row['runner_pools'])}",
        f"Max permissions {permissions or 'none'}",
        f"Limits {limits or 'none'}",
        f"Files {len(row['files'])}",
    ]
    lines.extend(
        f"  {safe(f['file'])}  {f['bytes']} bytes  sha256 {f['sha256']}" for f in row["files"]
    )
    if "pins" in row:
        lines.append(f"Recorded pins {len(row['pins'])}" if row["pins"] else "Recorded pins none")
        lines.extend(map(pin_line, row["pins"]))
    return "\n".join(lines)


def manifest_block(data):
    runtime = data["worker_runtime"]
    lines = [
        f"Actions manifest {safe(data['manifest_version'])}  schema {safe(data['schema'])}"
        f" v{data['schema_version']}  engine {safe(data['engine_revision'])}",
        "Execution on this installation "
        + ("enabled" if data["execution_enabled"] else "disabled")
        + "  redistribution "
        + ("enabled" if data["redistribution_enabled"] else "disabled")
        + f"  license baseline {safe(data['license_baseline'])}",
        f"Worker {safe(runtime['name'])} ({safe(runtime['language'])}, {safe(runtime['license'])})"
        f"  status {safe(runtime['status'])}",
        "Parsers "
        + (
            ", ".join(f"{safe(k)} {safe(v)}" for k, v in sorted(data["parser_packages"].items()))
            or "none"
        ),
        "Reviewed action pins (approved sources; status is execution support)",
    ]
    lines.extend(
        f"  {safe(p['ref'])}  {safe(p['repository'])} {safe(p['tag'])}  commit {p['commit']}"
        f"  {safe(p['license'])}  {p['status']}"
        for p in data["reviewed_action_pins"]
    )
    if not data["reviewed_action_pins"]:
        lines.append("  none")
    lines.append("Capabilities")
    for row in data["capabilities"]:
        lines.append(
            f"  {row['id']}  {row['status']}  {row['area']}  {safe(row['target_milestone'])}"
        )
        conditions = " ".join(row["conditions"].split())
        if len(conditions) > CONDITIONS_SHOWN:
            conditions = conditions[: CONDITIONS_SHOWN - 1] + "\u2026"
        lines.append(f"    {safe(conditions)}")
    if not data["capabilities"]:
        lines.append("  none")
    lines.append("Full conditions and evidence: gp --json actions manifest")
    return "\n".join(lines)


def requirements_block(args, data):
    queue = "queue checks required" if data["queue"] else "no queue checks"
    head = f"Branch {safe(data['branch'])}  version {data['version']}  {queue}"
    if not data["jobs"]:
        return head + "\nNo required Actions jobs."
    rows = [f"  {safe(row['path'])}  {safe(row['job'])}" for row in data["jobs"]]
    return "\n".join([head, "Required jobs", *rows])


def human(args, data):
    match args.action:
        case "actions_manifest":
            return manifest_block(data)
        case "actions_list":
            if not data["items"]:
                return "No approved Actions workflow policies."
            return "\n".join([*map(policy_line, data["items"]), EXECUTION_NOTE])
        case "actions_show":
            return policy_block(data) + "\n" + EXECUTION_NOTE
        case "actions_history":
            return page_lines(
                data,
                policy_block,
                f"actions workflow history {args.id} {args.policy}",
                "No revisions.",
            )
        case "actions_requirements":
            return requirements_block(args, data)
    raise ValueError(args.action)
