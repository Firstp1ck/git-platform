"""Bounded Git snapshot reader and workflow validation helper for M1.

Reads a single bare Git commit outside any SQL transaction (caller holds
publication.locked), materializes only bounded regular YAML/action files into
a private temporary directory without running hooks or following symlinks, and
invokes the pinned offline Node validator (`preview.mjs`) with strict timeouts
and size ceilings.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings

from ..errors import Limit, Problem, Unavailable, invalid
from ..publication import OID
from . import manifest

WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/\\$@\0]+\.(?:yml|yaml)\Z")
REF_NAME = re.compile(r"[^\0\r\n]{1,255}\Z")

MAX_EXPORT_FILES = 128
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_EXPORT_BYTES = 2 * 1024 * 1024
VALIDATOR_TIMEOUT_SECONDS = 15
VALIDATOR_MAX_STDOUT = 1024 * 1024

REPO_ROOT = Path(__file__).resolve().parents[3]
PREVIEW_SCRIPT = REPO_ROOT / "tests" / "actions" / "validation" / "preview.mjs"


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def check_workflow_path(path):
    if (
        not isinstance(path, str)
        or len(path.encode("utf-8")) > 255
        or ".." in path.split("/")
        or not WORKFLOW_PATH.fullmatch(path)
    ):
        raise invalid("Workflow path must be .github/workflows/NAME.yml or .yaml.")
    return path


def resolve_commit(work, ref):
    """Resolve a branch name, full ref, or 40-hex commit OID to an exact commit OID."""
    if not isinstance(ref, str) or not REF_NAME.fullmatch(ref):
        raise invalid("Expected a branch name, ref, or 40-character commit OID.")
    if re.fullmatch(OID, ref):
        found = work.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", missing_ok=True)
        if not found:
            raise Problem(404, "commit_not_found", "Commit not found in repository.")
        return found.decode("ascii").strip()
    target_ref = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
    if target_ref.startswith("refs/heads/"):
        work.validate_branch(target_ref.removeprefix("refs/heads/"))
    resolved = work.ref(target_ref)
    if not resolved:
        raise Problem(404, "ref_not_found", "Reference not found in repository.")
    peeled = work.run("rev-parse", "--verify", "--quiet", f"{resolved}^{{commit}}", missing_ok=True)
    if not peeled:
        raise Problem(404, "commit_not_found", "Reference does not point to a commit.")
    return peeled.decode("ascii").strip()


def _is_candidate_yaml_path(rel_path):
    """Limit exported snapshot files to .github/** plus action.yml/yaml manifests."""
    parts = rel_path.split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False
    if parts[0] == ".github":
        return True
    return parts[-1] in ("action.yml", "action.yaml")


def _export_bounded_snapshot(work, commit_oid, workflow_path, target_dir):
    """Export relevant YAML/action tree entries at commit_oid into target_dir.

    Returns `(root_bytes, root_mode)` where `root_bytes` is None if the root
    workflow does not exist or is not a regular file at `commit_oid`.
    Symlink entries (`120000`) are materialized as inert sentinel symlinks so
    the validator reports their exact location without ever pointing outside
    `target_dir`.
    """
    raw_tree = work.run("ls-tree", "-r", "-l", "-z", commit_oid)
    entries = []
    for record in raw_tree.split(b"\0"):
        if not record:
            continue
        meta, _, path_bytes = record.partition(b"\t")
        if not path_bytes:
            continue
        try:
            rel_path = path_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if rel_path != workflow_path and not _is_candidate_yaml_path(rel_path):
            continue
        parts = meta.decode("ascii").split()
        if len(parts) < 4:
            continue
        mode, obj_type, obj_oid, size_str = parts[0], parts[1], parts[2], parts[3]
        if obj_type != "blob":
            continue
        size = int(size_str) if size_str.isdigit() else 0
        entries.append((rel_path, mode, obj_oid, size))

    entries.sort(key=lambda item: item[0])
    root_bytes = None
    root_mode = None
    exported_files = 0
    exported_bytes = 0

    for rel_path, mode, obj_oid, size in entries:
        if rel_path == workflow_path:
            root_mode = mode
        dest = Path(target_dir).joinpath(*rel_path.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            os.symlink("gp-refused-symlink", dest)
            continue
        if mode not in ("100644", "100755"):
            continue
        exported_files += 1
        if exported_files > MAX_EXPORT_FILES and rel_path != workflow_path:
            continue
        if size > MAX_FILE_BYTES + 1:
            # Materialize an oversized stub > 256 KiB so the validator reports the exact limit error.
            if rel_path == workflow_path or exported_bytes + MAX_FILE_BYTES + 1 <= MAX_TOTAL_EXPORT_BYTES:
                stub = b"#" * (MAX_FILE_BYTES + 1)
                dest.write_bytes(stub)
                exported_bytes += len(stub)
            continue
        if exported_bytes + size > MAX_TOTAL_EXPORT_BYTES and rel_path != workflow_path:
            continue
        blob = work.run("cat-file", "blob", obj_oid)
        dest.write_bytes(blob)
        exported_bytes += len(blob)
        if rel_path == workflow_path:
            root_bytes = blob

    return root_bytes, root_mode


def _validator_command():
    node_bin = getattr(settings, "ACTIONS_NODE_BIN", "/usr/bin/node")
    script = Path(getattr(settings, "ACTIONS_VALIDATOR_SCRIPT", PREVIEW_SCRIPT))
    if not os.path.isfile(node_bin) or not os.access(node_bin, os.X_OK):
        raise Unavailable("Actions validator runtime")
    if not script.is_file():
        raise Unavailable("Actions validator helper")
    return node_bin, str(script)


def compute_digests(path, files, pins, triggers, runner_pools, max_permissions):
    """Compute graph_sha256 and source-commit-independent approval_fingerprint."""
    norm_files = sorted(
        [{"file": f["file"], "sha256": f["sha256"], "bytes": f["bytes"]} for f in files],
        key=lambda x: x["file"],
    )
    norm_pins = sorted(
        [{"ref": p["ref"], "commit": p["commit"]} for p in pins],
        key=lambda x: (x["ref"], x["commit"]),
    )
    graph_sha256 = sha256_bytes(
        canonical_json({"path": path, "files": norm_files, "pins": norm_pins}).encode("ascii")
    )
    approval_fingerprint = sha256_bytes(
        canonical_json(
            {
                "path": path,
                "files": norm_files,
                "pins": norm_pins,
                "triggers": sorted(triggers),
                "runner_pools": sorted(runner_pools),
                "max_permissions": max_permissions,
            }
        ).encode("ascii")
    )
    return graph_sha256, approval_fingerprint


def validate_at_commit(work, ref, path):
    """Validate one workflow path at ref/oid in a bare Git repository (outside SQL).

    Returns a structured validation dict with `executable: False`.
    """
    workflow_path = check_workflow_path(path)
    commit_oid = resolve_commit(work, ref)
    node_bin, script = _validator_command()

    with tempfile.TemporaryDirectory(prefix="gp-actions-val-") as tmp:
        os.chmod(tmp, 0o700)
        root_bytes, root_mode = _export_bounded_snapshot(work, commit_oid, workflow_path, tmp)
        if root_mode is None:
            raise Problem(404, "workflow_not_found", f"{workflow_path} does not exist at {commit_oid}.")
        try:
            done = subprocess.run(
                [node_bin, script, tmp, workflow_path],
                capture_output=True,
                timeout=VALIDATOR_TIMEOUT_SECONDS,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
        except subprocess.TimeoutExpired:
            raise Unavailable("Actions validator timed out") from None

    if len(done.stdout) > VALIDATOR_MAX_STDOUT:
        raise Limit()
    try:
        report = json.loads(done.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Unavailable("Actions validator returned malformed output") from None

    if done.returncode == 2 or "error" in report:
        err = report.get("error") or {}
        code = err.get("code") or "validator_error"
        reason = err.get("reason") or "Workflow validation failed."
        if code == "root_not_found":
            raise Problem(404, "workflow_not_found", reason)
        raise Problem(400, code, reason)

    status = report.get("status")
    if status not in ("valid", "invalid", "unsupported"):
        raise Unavailable("Actions validator returned unknown status")

    files = report.get("files") or []
    pins = report.get("pins") or []
    diagnostics = report.get("diagnostics") or []
    preview = report.get("preview") or {}
    triggers = preview.get("triggers") or []
    runner_pools = preview.get("runner_pools") or []
    max_permissions = preview.get("max_permissions") or {"contents": "read"}
    limits = preview.get("limits") or {}
    jobs = preview.get("jobs") or []
    local_dependencies = preview.get("local_dependencies") or []

    root_sha256 = sha256_bytes(root_bytes) if root_bytes is not None else ""
    graph_sha256, approval_fingerprint = compute_digests(
        workflow_path, files, pins, triggers, runner_pools, max_permissions
    )

    return {
        "version": 1,
        "executable": False,
        "engine_revision": manifest.ENGINE_REVISION,
        "path": workflow_path,
        "source_commit": commit_oid,
        "status": status,
        "root_bytes": root_bytes,
        "root_sha256": root_sha256,
        "graph_sha256": graph_sha256,
        "approval_fingerprint": approval_fingerprint,
        "files": files,
        "pins": pins,
        "local_dependencies": local_dependencies,
        "triggers": triggers,
        "runner_pools": runner_pools,
        "max_permissions": max_permissions,
        "jobs": jobs,
        "limits": limits,
        "diagnostics": diagnostics,
    }
