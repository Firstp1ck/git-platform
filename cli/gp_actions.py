"""YAML Actions manifest, workflow policies and required jobs, owner validation and writes,
manual dispatch, run inspection and control, artifact promotion and cache management.

Actions commands never fall back to native `gp workflow` automation or its dispatch tokens.
Response checks follow backend/hosting/actions/{manifest,definitions,validator,views,
requirements,promotion,cache_management}.py and the Node helper tests/actions/validation/preview.mjs.
"""

import json
import re
from urllib.parse import urlencode

import gp_actions_artifacts
import gp_actions_caches
import gp_actions_control
import gp_actions_deployments as deployments
import gp_actions_environments as environments
import gp_actions_inspect
import gp_actions_logs
import gp_actions_reviews as reviews
import gp_actions_runs
import gp_actions_secrets as secrets
import gp_actions_variables as variables
from gp_actions_runs import sha256, workflow_path
from gp_http import strict_json
from gp_response import (
    branch_name,
    command,
    page,
    page_lines,
    positive,
    safe,
    sha1,
    shell_argument,
    slug,
    text,
    timestamp,
)
from gp_transfer import UsageError, checked_bytes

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
# Mirrors requirements.JOB_KEY on the server.
JOB_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:/[A-Za-z_][A-Za-z0-9_-]*)*")
# requirements.MAX_REQUIREMENTS on the server.
MAX_REQUIRED_JOBS = 16
CONDITIONS_SHOWN = 240
CONTROL = ("actions_run_cancel", "actions_run_rerun")
STATUSES = ("valid", "invalid", "unsupported")
DEPENDENCY_KINDS = ("local_action", "local_workflow")
DIAGNOSTIC_FIELDS = {
    "file",
    "line",
    "column",
    "path",
    "key",
    "kind",
    "code",
    "reason",
    "capability",
}
CHANGE_FIELDS = (
    "files_added",
    "files_removed",
    "files_modified",
    "pins_added",
    "pins_removed",
    "pins_modified",
)
PREVIEW_FIELDS = {
    "version",
    "executable",
    "status",
    "path",
    "source_commit",
    "root_sha256",
    "graph_sha256",
    "approval_fingerprint",
    "engine_revision",
    "triggers",
    "runner_pools",
    "max_permissions",
    "jobs",
    "files",
    "pins",
    "local_dependencies",
    "limits",
    "diagnostics",
    "changed_pins",
    "current_policy",
}
CURRENT_FIELDS = {
    "id",
    "version",
    "enabled",
    "approval_fingerprint",
    "source_commit",
    "matches_active_approval",
}
# Terminal output stays bounded; --json keeps every diagnostic.
DIAGNOSTICS_SHOWN = 40
REASON_SHOWN = 240
# preview.mjs echoes every nonempty runner label, even when the selection is unsupported, and
# validator.py caps the validator's stdout at 1 MiB. A JSON array entry needs at least two
# quotes, one character and a separator (or the closing bracket), which bounds the count.
VALIDATOR_BYTES = 1024 * 1024
RUNNER_LABELS = VALIDATOR_BYTES // 4
# Large enough to show every label the validator returns for a realistic selection in full.
RUNNER_LABELS_SHOWN = 128
RUNNER_LABEL_SHOWN = 256
EXECUTION_NOTE = (
    "An enabled policy records approval only. Whether a worker can run it depends on the"
    " installation (gp actions manifest) and an enrolled runner pool."
)


def endpoint(args):
    if args.action == "actions_manifest":
        return "/api/v1/actions/manifest", None
    root = f"/api/v1/repos/{args.id}/actions"
    if args.action.startswith("actions_secret_"):
        return secrets.endpoint(args, root)
    if args.action.startswith("actions_deployment_"):
        return deployments.endpoint(args, root)
    if args.action.startswith("actions_review_"):
        return reviews.endpoint(args, root)
    if args.action.startswith("actions_environment_"):
        return environments.endpoint(args, root)
    if args.action.startswith("actions_variable_"):
        return variables.endpoint(args, root)
    match args.action:
        case "actions_cache_list":
            path = f"{root}/caches"
            return (f"{path}?before={args.before}" if args.before else path), None
        case "actions_cache_usage":
            return f"{root}/caches/usage", None
        case "actions_cache_delete":
            return f"{root}/caches/{args.cache}/delete", {}
        case "actions_artifact_list" | "actions_artifact_download":
            return f"{root}/runs/{args.run}/artifacts", None
        case "actions_artifact_promote":
            path = f"{root}/runs/{args.run}/artifacts/{args.file_id}/promote"
            return path, gp_actions_artifacts.promotion_body(args)
        case "actions_list":
            return root, None
        case "actions_show":
            return f"{root}/{args.policy}", None
        case "actions_history":
            path = f"{root}/{args.policy}/history"
            return (path + "?" + urlencode({"before": args.before}) if args.before else path), None
        case "actions_requirements":
            return f"{root}/required_jobs?" + urlencode({"branch": args.branch}), None
        case "actions_validate":
            return f"{root}/validate", {"path": args.path, "ref": args.ref}
        case "actions_approve":
            # The commit, never a moving branch, so the server approves what the owner reviewed.
            return f"{root}/approve", {"path": args.path, "ref": args.oid, "version": args.version}
        case "actions_disable":
            return f"{root}/{args.policy}/disable", {}
        case "actions_require":
            # The server parses the same lines (requirements.parse) and compares queue as text.
            return f"{root}/required_jobs", {
                "branch": args.branch,
                "version": args.version,
                "jobs": "\n".join(f"{row['path']}:{row['job']}" for row in selected_jobs(args)),
                "queue": args.queue_choice,
            }
        case "actions_run_list":
            path = f"{root}/runs"
            return (path + "?" + urlencode({"before": args.before}) if args.before else path), None
        case "actions_run_show" | "actions_run_jobs":
            # Both read the same detail document, so --json is identical for the two.
            return f"{root}/runs/{args.run}", None
        case "actions_run_logs":
            # One job only; a refused selection is reported, never replaced by another job.
            path = f"{root}/runs/{args.run}/logs"
            return (path + "?" + urlencode({"job": args.job}) if args.job else path), None
        case "actions_run_cancel" | "actions_run_rerun":
            # One POST to the run's own endpoint; the selection is sent exactly as given.
            verb = "cancel" if args.action == "actions_run_cancel" else "rerun"
            return f"{root}/runs/{args.run}/{verb}", gp_actions_control.body(args)
        case "actions_dispatch":
            # The pinned commit, never a branch, so a moved ref cannot change what runs.
            return f"{root}/{args.policy}/dispatch", {
                "ref": args.oid,
                "inputs": dispatch_inputs(args),
            }
    raise ValueError(args.action)


def dispatch_inputs(args):
    """Read the typed inputs object, or {} without a file. Sets args.inputs and args.sha256.

    The digest only identifies the local bytes for a retry; it is never sent to the server.
    """
    if args.file is None:
        if args.sha256 is not None:
            raise UsageError("--sha256 identifies an inputs file. Add --inputs-file or remove it.")
        args.inputs = {}
        return args.inputs
    if args.request_id and not args.sha256:
        raise UsageError(
            "A dispatch retry with --inputs-file and --request-id requires the original --sha256 HEX."
        )
    raw = checked_bytes(args, gp_actions_runs.INPUTS_LIMIT)
    try:
        values = strict_json(raw.decode("utf-8"), general=True)
    except (ValueError, RecursionError):
        # The parser's message can quote the file, so it is not shown.
        raise UsageError(
            "Invalid inputs file. Use strict UTF-8 JSON: one object with unique names."
        ) from None
    try:
        args.inputs = gp_actions_runs.check_inputs(values)
    except gp_actions_runs.InputError as error:
        raise UsageError(str(error)) from None
    return args.inputs


def selected_jobs(args):
    """Check the replacement or --clear selection locally. Sets args.selected and args.queue_choice.

    Every refusal happens before anything is sent. Entries split at the last colon, as
    requirements.parse does, so nested reusable-workflow job keys keep their slashes.
    """
    jobs, queue = args.jobs, args.queue
    if args.clear:
        if jobs or queue is not None:
            raise UsageError(
                "--clear replaces every --job and --queue argument. Use either --clear alone or"
                " --job PATH:JOB with --queue true|false."
            )
        args.selected, args.queue_choice = [], "false"
        return args.selected
    if not jobs:
        raise UsageError(
            "Select the complete new list with --job PATH:JOB and --queue true|false,"
            " or remove every required job and queue check with --clear."
        )
    if queue is None:
        raise UsageError(
            "Replacing the required jobs needs an explicit --queue true or --queue false,"
            " so queue checks are never dropped by accident."
        )
    rows = []
    for entry in jobs:
        # requirements.parse splits the body at LF; CR would survive inside a path.
        if "\n" in entry or "\r" in entry:
            raise UsageError("Each --job must be one line without CR or LF.")
        path, separator, key = entry.rpartition(":")
        row = {"path": path, "job": key}
        if not separator or not requirement(row):
            raise UsageError(
                f"Invalid --job {safe(entry)}. Use .github/workflows/NAME.yml:JOB with a job ID"
                " such as build or call/build."
            )
        rows.append(row)
    keys = [(row["path"], row["job"]) for row in rows]
    if len(set(keys)) != len(keys):
        raise UsageError("Each --job must name a distinct workflow path and job.")
    if len(rows) > MAX_REQUIRED_JOBS:
        raise UsageError(f"List at most {MAX_REQUIRED_JOBS} required jobs.")
    args.selected = sorted(rows, key=lambda row: (row["path"], row["job"]))
    args.queue_choice = queue
    return args.selected


def validation_ref(value):
    """A ref the server's validator resolves: a full lowercase SHA-1, a refs/ name or a branch."""
    if not isinstance(value, str) or not re.fullmatch(r"[^\0\r\n]{1,255}", value):
        return False
    return sha1(value) or branch_name(value)


def object_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value))


def token(value, limit=64):
    return isinstance(value, str) and bool(
        re.fullmatch(rf"[a-z0-9][a-z0-9_.-]{{0,{limit - 1}}}", value)
    )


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


def required_receipt(args, data):
    """The replacement as recorded: exactly the requested list at the given or the next version.

    The same version means the server found nothing to change. A replay returns the recorded
    state, which can be older than the current rule.
    """
    expected = int(args.version)
    return (
        requirements(args, data)
        and data["jobs"] == args.selected
        and data["queue"] is (args.queue_choice == "true")
        and data["version"] in (expected, expected + 1)
    )


def nullable(value, check):
    return value is None or check(value)


def tree_fields(row):
    """Optional local action tree binding; absent when the server could not hash the tree."""
    return ("tree_oid" not in row or sha1(row["tree_oid"])) and all(
        sha256(row[key]) for key in row.keys() & FILE_DIGESTS
    )


def dependency(row):
    if not isinstance(row, dict):
        return False
    base = {"file", "sha256", "bytes", "kind"}
    extra = {"using"} if row.get("kind") == "local_action" else set()
    return (
        base <= row.keys() <= base | extra | FILE_DIGESTS | {"tree_oid"}
        and row["kind"] in DEPENDENCY_KINDS
        and text(row["file"], 255)
        and sha256(row["sha256"])
        and count(row["bytes"])
        and nullable(row.get("using"), lambda value: text(value, 64, blank=True))
        and tree_fields(row)
    )


def remote_pin(row):
    return (
        isinstance(row, dict)
        and {"ref", "commit"} <= row.keys() <= {"ref", "commit", "content_sha256"}
        and text(row["ref"], 255)
        and object_id(row["commit"])
        and ("content_sha256" not in row or sha256(row["content_sha256"]))
    )


def runner_label(value):
    """A nonempty label within the validator's output bound; whitespace-only labels are kept."""
    return (
        text(value, VALIDATOR_BYTES, blank=True)
        and value != ""
        and len(value.encode()) <= VALIDATOR_BYTES
    )


def runner_labels(values):
    return (
        isinstance(values, list) and len(values) <= RUNNER_LABELS and all(map(runner_label, values))
    )


def job(row):
    if not (isinstance(row, dict) and row.keys() == {"file", "id", "runs_on", "uses"}):
        return False
    runs_on = row["runs_on"]
    return (
        text(row["file"], 255)
        and text(row["id"], 255)
        # A selection may repeat labels; the list stays in the order the workflow gave it.
        and (
            runs_on is None
            or runner_label(runs_on)
            or (runner_labels(runs_on) and len(runs_on) >= 1)
        )
        and nullable(row["uses"], lambda value: text(value, 1000))
    )


def diagnostic(row):
    """Diagnostics keep the validator's located fields; JSON drops any it left undefined."""
    if not (
        isinstance(row, dict)
        and {"kind", "code", "reason"} <= row.keys() <= DIAGNOSTIC_FIELDS
        and row["kind"] in ("invalid", "unsupported")
        and text(row["code"], 128)
        and text(row["reason"], 4000)
    ):
        return False
    located = all(nullable(row.get(key), count) for key in ("line", "column"))
    labels = all(
        nullable(row.get(key), lambda value: text(value, 1000, blank=True))
        for key in ("file", "path", "key", "capability")
    )
    return located and labels


def changes(value):
    return (
        isinstance(value, dict)
        and value.keys() == set(CHANGE_FIELDS)
        and all(strings(value[key], 256) for key in CHANGE_FIELDS)
    )


def current_policy(data):
    row = data["current_policy"]
    if row is None:
        return True
    return (
        isinstance(row, dict)
        and row.keys() == CURRENT_FIELDS
        and positive(row["id"])
        and positive(row["version"])
        and type(row["enabled"]) is bool
        and sha256(row["approval_fingerprint"])
        and sha1(row["source_commit"])
        and type(row["matches_active_approval"]) is bool
        # The server's own rule (definitions.build_preview); a mismatch means a broken report.
        and row["matches_active_approval"]
        == (
            row["enabled"]
            and data["status"] == "valid"
            and row["approval_fingerprint"] == data["approval_fingerprint"]
        )
    )


def preview(args, data):
    if not (
        data.keys() == PREVIEW_FIELDS
        and data["version"] == 1
        and type(data["version"]) is int
        and data["executable"] is False
        and data["status"] in STATUSES
        and data["path"] == args.path
        and sha1(data["source_commit"])
        and (not sha1(args.ref) or data["source_commit"] == args.ref)
        and (
            sha256(data["root_sha256"]) or (data["root_sha256"] == "" and data["status"] != "valid")
        )
        and sha256(data["graph_sha256"])
        and sha256(data["approval_fingerprint"])
        and text(data["engine_revision"], 64)
        and strings(data["triggers"], 64, 64)
        and runner_labels(data["runner_pools"])
        and len(set(data["runner_pools"])) == len(data["runner_pools"])
        and mapping(data["max_permissions"], lambda value: text(value, 16))
        and mapping(data["limits"], count)
        and isinstance(data["jobs"], list)
        and len(data["jobs"]) <= 1024
        and all(map(job, data["jobs"]))
        and isinstance(data["files"], list)
        and len(data["files"]) <= 256
        and all(map(policy_file, data["files"]))
        and len({row["file"] for row in data["files"]}) == len(data["files"])
        and isinstance(data["pins"], list)
        and len(data["pins"]) <= 256
        and all(map(remote_pin, data["pins"]))
        and len({row["ref"] for row in data["pins"]}) == len(data["pins"])
        and isinstance(data["local_dependencies"], list)
        and len(data["local_dependencies"]) <= 256
        and all(map(dependency, data["local_dependencies"]))
        and isinstance(data["diagnostics"], list)
        and len(data["diagnostics"]) <= 1000
        and all(map(diagnostic, data["diagnostics"]))
        and changes(data["changed_pins"])
        and current_policy(data)
    ):
        return False
    kinds = {row["kind"] for row in data["diagnostics"]}
    status = "invalid" if "invalid" in kinds else "unsupported" if kinds else "valid"
    # A valid workflow always has its root file in the graph.
    return data["status"] == status and (status != "valid" or bool(data["files"]))


def written(args, data):
    """The approve or disable response is the new immutable revision this request asked for."""
    if not (policy(data, pins=True) and data["path"] == getattr(args, "path", data["path"])):
        return False
    if args.action == "actions_approve":
        return (
            data["enabled"] is True
            and data["version"] == int(args.version) + 1
            and data["source_commit"] == args.oid
        )
    return data["enabled"] is False and data["id"] > args.policy and data["version"] >= 2


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        if args.action.startswith("actions_secret_"):
            return secrets.validate(args, data)
        if args.action.startswith("actions_deployment_"):
            return deployments.validate(args, data)
        if args.action.startswith("actions_review_"):
            return reviews.validate(args, data)
        if args.action.startswith("actions_environment_"):
            return environments.validate(args, data)
        if args.action.startswith("actions_variable_"):
            return variables.validate(args, data)
        match args.action:
            case "actions_cache_list":
                return page(data, args.before, gp_actions_caches.entry)
            case "actions_cache_usage":
                return gp_actions_caches.usage(data)
            case "actions_cache_delete":
                return data.keys() == {"id"} and positive(data["id"]) and data["id"] == args.cache
            case "actions_artifact_list" | "actions_artifact_download":
                return gp_actions_artifacts.listing(data)
            case "actions_artifact_promote":
                return data.keys() == {"id"} and positive(data["id"])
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
            case "actions_require":
                return required_receipt(args, data)
            case "actions_validate":
                return preview(args, data)
            case "actions_approve" | "actions_disable":
                return written(args, data)
            case "actions_run_list":
                return gp_actions_inspect.runs_page(args, data)
            case "actions_run_show" | "actions_run_jobs":
                return gp_actions_inspect.detail(args, data)
            case "actions_run_logs":
                return gp_actions_logs.document(args, data)
            case "actions_run_cancel":
                return gp_actions_control.cancelled(args, data)
            case "actions_run_rerun":
                return gp_actions_control.reran(args, data, getattr(args, "identity", None))
            case "actions_dispatch":
                return workflow_path(data["path"]) and gp_actions_runs.dispatched(
                    args, data, getattr(args, "identity", None)
                )
    except (KeyError, TypeError, ValueError):
        return False
    return False


def problem_hint(args, status, code):
    """Extra terminal guidance for a refused Actions request."""
    if args.action.startswith(
        ("actions_variable_", "actions_secret_", "actions_environment_", "actions_review_")
    ):
        return ""
    if args.action.startswith("actions_cache_"):
        return gp_actions_caches.hint(args, status, code)
    if args.action.startswith("actions_deployment_"):
        if status == 404:
            return (
                " Check repository access and deployment ID."
                " Older servers may not support deployment history."
            )
        return " Deployment history requires repository membership." if status == 403 else ""
    workflow = command(args, "actions workflow")
    if args.action == "actions_artifact_promote":
        return gp_actions_artifacts.promotion_hint(args, status, code)
    if args.action.startswith("actions_artifact_"):
        return gp_actions_artifacts.hint(args, status)
    unsupported = ("actions_manifest", "actions_list", "actions_requirements")
    if args.action == "actions_require":
        return require_hint(args, status, code, workflow)
    if args.action in CONTROL:
        return gp_actions_control.hint(args, status, code)
    if args.action.startswith("actions_run_"):
        return run_hint(args, status, code)
    if status == 404 and code == "not_found":
        if args.action in (*unsupported, "actions_validate", "actions_approve"):
            return " This server may not support Actions policies."
        if args.action == "actions_dispatch":
            return (
                f" Check the policy ID with {workflow} list {args.id}."
                " An older server may not support Actions dispatch."
            )
        return f" Check the policy ID with {workflow} list {args.id}."
    if args.action == "actions_dispatch":
        return dispatch_hint(args, status, code, workflow)
    if status == 403 and args.action == "actions_requirements":
        return " Reading required jobs needs repository administration."
    if status == 403 and args.action == "actions_validate":
        return " Validating needs repository administration."
    if status == 403 and args.action in ("actions_approve", "actions_disable"):
        return (
            " Only the repository owner can approve or disable Actions policies,"
            " with an unrestricted account token."
        )
    if code == "request_id_conflict":
        return " Repeat the original command exactly, or omit --request-id for a new request."
    if code == "actions_policy_changed":
        if args.action == "actions_approve":
            return (
                f" Validate again with {workflow} validate {args.id}"
                f" {shell_argument(args.path)} --ref {args.oid} and pass its current version."
            )
        return f" Check the current policy with {workflow} list {args.id}."
    if code == "actions_policy_disabled" and args.action == "actions_disable":
        return f" Check {workflow} history {args.id} {args.policy}."
    if args.action == "actions_approve" and code in ("actions_invalid", "actions_unsupported"):
        return (
            f" Review the diagnostics with {workflow} validate {args.id}"
            f" {shell_argument(args.path)} --ref {args.oid}."
        )
    return ""


def run_hint(args, status, code):
    if args.action == "actions_run_logs":
        hint = logs_hint(args, status, code)
        if hint is not None:
            return hint
    if status == 404 and code == "not_found":
        if args.action == "actions_run_list":
            return (
                f" Check the repository ID with {command(args, 'repo show')} {args.id}."
                " An older server may not support reading Actions runs."
            )
        return (
            f" Use the numeric run ID from {command(args, 'actions run list')} {args.id} or the"
            " dispatch receipt, not the #N run number. An older server may not support reading"
            " Actions runs."
        )
    if status == 404 and code == "repository_not_found":
        return f" Check the repository ID and your membership with {command(args, 'repo list')}."
    if status == 403:
        return " Reading Actions runs needs repository membership."
    return ""


def logs_hint(args, status, code):
    jobs = f"{command(args, 'actions run jobs')} {args.id} {args.run}"
    if status == 404 and code == "not_found" and args.job is not None:
        return (
            f" Use a job row ID from the latest attempt in {jobs}; gp never reads another job"
            " instead. An older server may not support reading Actions logs."
        )
    if status == 409 and code == "actions_logs_unavailable":
        return (
            " Logs appear once the job has finished and its cleanup is verified. Check the job"
            f" with {jobs}."
        )
    if status == 410 and code == "actions_logs_expired":
        return f" The retention period has ended. Job and step results remain in {jobs}."
    if status == 403:
        return " Reading Actions logs needs repository membership."
    return None


def invalid_hint(args):
    """Extra guidance for a response that failed validation; nothing has been printed."""
    if args.action in CONTROL:
        return (
            " The server may have recorded the request, but the reply did not match this gp"
            " version's checks for the run and operation; an older or newer server may send a"
            " different format. Check the run with gp actions run show before deciding."
        )
    if args.action.startswith("actions_run_"):
        return (
            " Nothing was printed. The run data did not match this gp version's checks; an older"
            " or newer server may send a different format. Use a gp version that matches the"
            " server, or report the command to the operator."
        )
    return ""


def require_hint(args, status, code, workflow):
    show = f"{workflow} requirements {args.id} --branch={shell_argument(args.branch)}"
    match code:
        case "not_found" if status == 404:
            return (
                f" Check the repository ID with {command(args, 'repo show')} {args.id}."
                " An older server may not support changing required Actions jobs."
            )
        case "forbidden" if status == 403:
            return " Changing required Actions jobs needs repository administration."
        case "policy_changed":
            return (
                f" Review the current rule with {show} and submit a new change with its version"
                " only if it still applies."
            )
        case "request_id_conflict":
            return (
                " That request ID was used for a different branch, version, job list or queue"
                " choice. Repeat the original command exactly, or omit --request-id for a new"
                " request."
            )
        case "invalid_input" if status == 400:
            return (
                f" Compare with {show} and {workflow} list {args.id}. Required jobs need a"
                " protected branch and enabled policies that run on pull_request. Queue checks"
                " also need merge_group and a rule that merges only through the queue."
            )
    return ""


def dispatch_hint(args, status, code, workflow):
    show = f"{workflow} show {args.id} {args.policy}"
    match code:
        case "forbidden" if status == 403:
            return " Dispatch needs write access to the repository."
        case "request_id_conflict":
            return (
                " That request ID was used for a different policy, commit or inputs. Repeat the"
                " original command exactly, or omit --request-id for a new run."
            )
        case "actions_policy_changed":
            return f" A newer revision replaced policy {args.policy}. Find it with {workflow} list {args.id}."
        case "actions_policy_disabled":
            return f" The owner disabled this policy. Check {workflow} history {args.id} {args.policy}."
        case "actions_approval_mismatch":
            return (
                f" Commit {args.oid} differs from the approved revision. Compare {show} with"
                f" {workflow} validate {args.id} PATH --ref {args.oid}."
            )
        case "actions_trigger_not_approved":
            return f" The approved revision has no workflow_dispatch trigger. Check {show}."
        case "actions_execution_disabled":
            return f" The operator has not enabled execution. Check {command(args, 'actions manifest')}."
        case "actions_pool_unavailable" | "actions_pool_policy_changed":
            return " No eligible runner pool accepts this workflow. Ask the operator."
        case "actions_queue_full":
            return " Wait for queued runs to finish before dispatching again."
    if code.startswith("actions_input_"):
        return f" Check the inputs file against the workflow_dispatch inputs in {show}."
    if code in ("actions_invalid", "actions_unsupported"):
        return f" Review the diagnostics with {workflow} validate {args.id} PATH --ref {args.oid}."
    return ""


def warning(args):
    """The pre-send notice for a receipt-protected write, printed with its request ID."""
    if args.action.startswith("actions_secret_"):
        return secrets.warning(args)
    if args.action.startswith("actions_review_"):
        return reviews.warning(args)
    if args.action.startswith("actions_environment_"):
        return environments.warning(args)
    if args.action.startswith("actions_variable_"):
        return variables.warning(args)
    if args.action == "actions_approve":
        target = "the first version" if args.version == "0" else f"version {int(args.version) + 1}"
        return (
            f"Approve {safe(args.path)} at commit {args.oid} as {target} in repository {args.id}."
            " The server validates the commit and resolves its pins again."
        )
    if args.action == "actions_disable":
        return (
            f"Disable Actions policy {args.policy} in repository {args.id}"
            " by appending a disabled revision."
        )
    if args.action == "actions_require":
        selected = args.selected
        target = f"branch {safe(args.branch)} in repository {args.id}"
        expected = f"Expected rule version {args.version}."
        if not selected:
            return f"Clear every required Actions job and queue checks for {target}. {expected}"
        queue = "on" if args.queue_choice == "true" else "off"
        count = f"{len(selected)} job" + ("" if len(selected) == 1 else "s")
        return (
            f"Replace the required Actions jobs for {target} with {count}, queue checks {queue}."
            f" {expected}"
        )
    if args.action == "actions_cache_delete":
        return f"Deleting cache {args.cache} in repository {args.id} can slow future jobs."
    if args.action == "actions_artifact_promote":
        return gp_actions_artifacts.promotion_warning(args)
    if args.action in CONTROL:
        return gp_actions_control.warning(args)
    if args.action == "actions_dispatch":
        source = "a reviewed inputs file" if args.file is not None else "no inputs"
        return (
            f"Dispatch Actions policy {args.policy} at commit {args.oid} in repository {args.id}"
            f" with {source}. Each new request ID can start a separate run."
        )
    return None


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


def required_block(args, data):
    expected = int(args.version)
    branch = safe(data["branch"])
    if data["version"] == expected:
        lead = f"No change: branch {branch} already had this selection at rule version {expected}."
    elif data["jobs"]:
        lead = f"Replaced the required Actions jobs for branch {branch}; rule version {data['version']}."
    else:
        lead = f"Cleared the required Actions jobs for branch {branch}; rule version {data['version']}."
    queue = "queue checks required" if data["queue"] else "no queue checks"
    count = len(data["jobs"])
    jobs = {0: "no required jobs", 1: "1 required job"}.get(count, f"{count} required jobs")
    lines = [lead, f"Recorded {jobs}, {queue}."]
    lines.extend(f"  {safe(row['path'])}  {safe(row['job'])}" for row in data["jobs"])
    lines.append(
        "This receipt records the rule when the request was applied; a replay can describe an"
        " older rule. Current rule: "
        f"{command(args, 'actions workflow requirements')} {args.id}"
        f" --branch={shell_argument(args.branch)}"
    )
    return "\n".join(lines)


def diagnostic_line(row):
    reason = " ".join(row["reason"].split())
    if len(reason) > REASON_SHOWN:
        reason = reason[: REASON_SHOWN - 1] + "\u2026"
    where = safe(row.get("file") or "?")
    if row.get("line") is not None:
        where += f":{row['line']}"
        if row.get("column") is not None:
            where += f":{row['column']}"
    key = f"  key {safe(row['key'])}" if row.get("key") else ""
    capability = f"  ({safe(row['capability'])})" if row.get("capability") else ""
    return f"  {where}  {row['kind']}  {safe(row['code'])}{key}  {safe(reason)}{capability}"


def tree_suffix(row):
    if "tree_oid" not in row:
        return ""
    return f"  tree {row['tree_oid']}  tree sha256 {row.get('tree_sha256', 'missing')}"


def runner_label_line(label):
    """Quote labels with surrounding whitespace, which would otherwise be invisible."""
    shown = label
    if len(shown) > RUNNER_LABEL_SHOWN:
        shown = shown[: RUNNER_LABEL_SHOWN - 1] + "\u2026"
    if label.strip() != label:
        shown = json.dumps(shown, ensure_ascii=False)
    return safe(shown)


def runner_labels_line(labels):
    if not labels:
        return "none"
    line = ", ".join(map(runner_label_line, labels[:RUNNER_LABELS_SHOWN]))
    if len(labels) > RUNNER_LABELS_SHOWN:
        line += f" and {len(labels) - RUNNER_LABELS_SHOWN} more; see gp --json"
    return line


def runs_on(value):
    if value is None:
        return "none"
    return runner_label_line(value) if isinstance(value, str) else runner_labels_line(value)


def current_line(args, data):
    row = data["current_policy"]
    if row is None:
        return "Current policy none  approve as initial version 0"
    match = "matches this report" if row["matches_active_approval"] else "does not match"
    return (
        f"Current policy {row['id']}  version {row['version']}  {state(row)}"
        f"  commit {row['source_commit']}  approval {match}"
    )


def next_step(args, data):
    if data["status"] != "valid":
        return f"Approval is refused while the status is {data['status']}."
    row = data["current_policy"]
    if row is not None and row["matches_active_approval"]:
        return "The enabled policy already approves this fingerprint."
    version = row["version"] if row is not None else 0
    return (
        f"To approve: {command(args, 'actions workflow approve')} {args.id} {shell_argument(args.path)}"
        f" --oid {data['source_commit']} --version {version}"
    )


def preview_block(args, data):
    permissions = ", ".join(
        f"{safe(k)}: {safe(v)}" for k, v in sorted(data["max_permissions"].items())
    )
    lines = [
        f"Status {data['status'].upper()}  {safe(data['path'])}",
        f"Commit {data['source_commit']}  from {safe(args.ref)}",
        f"Approval fingerprint {data['approval_fingerprint']}",
        f"Root sha256 {data['root_sha256'] or 'none'}  graph sha256 {data['graph_sha256']}"
        f"  engine {safe(data['engine_revision'])}",
        current_line(args, data),
        f"Triggers {joined(data['triggers'])}",
        f"Runner pools {runner_labels_line(data['runner_pools'])}",
        f"Max permissions {permissions or 'none'}",
        f"Jobs {len(data['jobs'])}" if data["jobs"] else "Jobs none",
    ]
    lines.extend(
        f"  {safe(row['file'])}  {safe(row['id'])}  runs-on {runs_on(row['runs_on'])}"
        + (f"  uses {safe(row['uses'])}" if row["uses"] else "")
        for row in data["jobs"]
    )
    lines.append(f"Files {len(data['files'])}" if data["files"] else "Files none")
    lines.extend(
        f"  {safe(f['file'])}  {f['bytes']} bytes  sha256 {f['sha256']}{tree_suffix(f)}"
        for f in data["files"]
    )
    if data["local_dependencies"]:
        lines.append(f"Local dependencies {len(data['local_dependencies'])}")
        lines.extend(
            f"  {row['kind']}  {safe(row['file'])}  sha256 {row['sha256']}{tree_suffix(row)}"
            for row in data["local_dependencies"]
        )
    lines.append(f"Reviewed pins {len(data['pins'])}" if data["pins"] else "Reviewed pins none")
    lines.extend(
        f"  {safe(row['ref'])}  commit {row['commit']}  "
        + (
            f"content {row['content_sha256']}"
            if "content_sha256" in row
            else "content digest not recorded"
        )
        for row in data["pins"]
    )
    changed = data["changed_pins"]
    against = "current policy" if data["current_policy"] else "no policy"
    shown = [(key, changed[key]) for key in CHANGE_FIELDS if changed[key]]
    lines.append(f"Changes against {against}" + ("" if shown else " none"))
    lines.extend(f"  {key.replace('_', ' ')}  {joined(values)}" for key, values in shown)
    diagnostics = data["diagnostics"]
    lines.append(f"Diagnostics {len(diagnostics)}" if diagnostics else "Diagnostics none")
    lines.extend(map(diagnostic_line, diagnostics[:DIAGNOSTICS_SHOWN]))
    if len(diagnostics) > DIAGNOSTICS_SHOWN:
        lines.append(
            f"  {len(diagnostics) - DIAGNOSTICS_SHOWN} more; see gp --json actions workflow validate"
        )
    lines.append(next_step(args, data))
    lines.append(
        "Validation approves nothing. Approval validates the commit again and records the pins"
        " the server resolves then."
    )
    return "\n".join(lines)


def written_block(args, data):
    if args.action == "actions_approve":
        lead = (
            f"Approved policy {data['id']}: {safe(data['path'])} version {data['version']}"
            f" at commit {data['source_commit']}."
        )
        note = (
            "Compare the fingerprint and pins with the preview; the server resolved the pins"
            " again. Pending runs of earlier revisions of this path were invalidated."
        )
    else:
        lead = (
            f"Disabled: policy {data['id']} (version {data['version']}) replaces policy"
            f" {args.policy}."
        )
        note = (
            "Pending runs of this path were invalidated. To enable it again, validate and approve"
            f" with --version {data['version']}."
        )
        return "\n".join([lead, policy_block(data), note])
    return "\n".join([lead, policy_block(data), note, EXECUTION_NOTE])


def human(args, data):
    if args.action.startswith("actions_secret_"):
        return secrets.human(args, data)
    if args.action.startswith("actions_deployment_"):
        return deployments.human(args, data)
    if args.action.startswith("actions_review_"):
        return reviews.human(args, data)
    if args.action.startswith("actions_environment_"):
        return environments.human(args, data)
    if args.action.startswith("actions_variable_"):
        return variables.human(args, data)
    match args.action:
        case "actions_cache_list":
            return gp_actions_caches.list_block(args, data)
        case "actions_cache_usage":
            return gp_actions_caches.usage_block(data)
        case "actions_cache_delete":
            return f"Deletion receipt for cache {args.cache} in repository {args.id}."
        case "actions_artifact_promote":
            return (
                f"Promotion receipt for artifact {args.file_id} in run {args.run},"
                f" repository {args.id}: release {args.release}, asset {data['id']} ({args.filename})."
            )
        case "actions_artifact_list":
            return "\n".join(map(gp_actions_artifacts.summary, data["items"])) or "No artifacts."
        case "actions_artifact_download":
            return f"Saved {safe(args.output)}\n" + gp_actions_artifacts.summary(data)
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
        case "actions_require":
            return required_block(args, data)
        case "actions_validate":
            return preview_block(args, data)
        case "actions_approve" | "actions_disable":
            return written_block(args, data)
        case "actions_dispatch":
            return gp_actions_runs.receipt_block(data)
        case "actions_run_list":
            return gp_actions_inspect.list_block(args, data)
        case "actions_run_show":
            return gp_actions_inspect.show_block(args, data)
        case "actions_run_jobs":
            return gp_actions_inspect.jobs_block(args, data)
        case "actions_run_logs":
            return gp_actions_logs.block(args, data)
        case "actions_run_cancel":
            return gp_actions_control.cancel_block(args, data)
        case "actions_run_rerun":
            return gp_actions_control.rerun_block(args, data)
    raise ValueError(args.action)
