"""Bounded Git snapshot reader and workflow validation helper for M1.

Reads a single bare Git commit outside any SQL transaction (caller holds
publication.locked), exports only the referenced workflow/action closure into a
private temporary directory with strict entry, byte, and time limits without
running hooks or following symlinks, and invokes the pinned offline Node
validator (`preview.mjs`).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from django.conf import settings

from ..errors import Limit, Problem, Unavailable, invalid
from ..publication import OID
from . import manifest

WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/\\$@\0]+\.(?:yml|yaml)\Z")
REF_NAME = re.compile(r"[^\0\r\n]{1,255}\Z")

MAX_CLOSURE_PASSES = 12
MAX_EXPORT_ENTRIES = 128
MAX_EXPORT_FILES = 33  # graph.mjs LIMITS.files (32) + 1 so graph.mjs emits file_limit
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_EXPORT_BYTES = 1024 * 1024 + MAX_FILE_BYTES + 1
MAX_ACTION_TREE_ENTRIES = 4096
EXPORT_DEADLINE_SECONDS = 5.0
VALIDATOR_TIMEOUT_SECONDS = 15.0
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


def _validator_command():
    configured = getattr(settings, "ACTIONS_NODE_BIN", None) or os.environ.get(
        "GIT_PLATFORM_ACTIONS_NODE_BIN"
    )
    candidates = [configured] if configured else [
        shutil.which("node"),
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    node_bin = next(
        (c for c in candidates if c and os.path.isfile(c) and os.access(c, os.X_OK)),
        None,
    )
    if node_bin is None:
        raise Unavailable("Actions validator runtime")
    script = Path(getattr(settings, "ACTIONS_VALIDATOR_SCRIPT", PREVIEW_SCRIPT))
    if not script.is_file():
        raise Unavailable("Actions validator helper")
    return node_bin, str(script)


def _clean_segments(rel_path):
    if not isinstance(rel_path, str) or "\\" in rel_path or "\0" in rel_path:
        return None
    parts = [p for p in rel_path.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return parts


class _ClosureExporter:
    """Export only the referenced workflow/action closure from one bare Git commit."""

    def __init__(self, work, commit_oid, target_dir):
        self.work = work
        self.commit_oid = commit_oid
        self.target_dir = Path(target_dir)
        self.deadline = time.monotonic() + EXPORT_DEADLINE_SECONDS
        self.entries_created = 0
        self.files_exported = 0
        self.bytes_exported = 0
        self.materialized = set()
        self.symlinks = set()
        self.entry_cache = {}
        self.root_bytes = None
        self.root_exists = False

    def _check_deadline(self):
        if time.monotonic() > self.deadline:
            raise Unavailable("Actions snapshot export timed out")

    def _reserve_entry(self):
        if self.entries_created >= MAX_EXPORT_ENTRIES:
            raise Limit()
        self.entries_created += 1

    def _lookup_entry(self, rel_path):
        if rel_path in self.entry_cache:
            return self.entry_cache[rel_path]
        self._check_deadline()
        raw = self.work.run("ls-tree", "-l", "-z", self.commit_oid, "--", rel_path)
        entry = None
        for record in raw.split(b"\0"):
            if not record:
                continue
            meta, _, path_bytes = record.partition(b"\t")
            try:
                found_path = path_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if found_path != rel_path:
                continue
            parts = meta.decode("ascii").split()
            if len(parts) < 4:
                continue
            mode, obj_type, obj_oid, size_str = parts[0], parts[1], parts[2], parts[3]
            size = int(size_str) if size_str.isdigit() else 0
            entry = (mode, obj_type, obj_oid, size)
            break
        self.entry_cache[rel_path] = entry
        return entry

    def materialize_path(self, rel_path, *, is_root=False):
        """Materialize `rel_path` (and its ancestor directories) into `target_dir`.

        Returns True if any new filesystem entry was created.
        """
        segments = _clean_segments(rel_path)
        if not segments:
            return False

        created_any = False
        prefix_parts = []
        for idx, part in enumerate(segments):
            prefix_parts.append(part)
            prefix = "/".join(prefix_parts)
            is_leaf = idx == len(segments) - 1

            if prefix in self.symlinks:
                return created_any
            if prefix in self.materialized:
                continue

            entry = self._lookup_entry(prefix)
            if entry is None:
                return created_any

            mode, obj_type, obj_oid, size = entry
            dest = self.target_dir.joinpath(*prefix_parts)

            if is_root and is_leaf:
                self.root_exists = True

            if mode == "120000" or mode == "160000":
                # Sentinel symlink lets graph.mjs diagnose symlinks/submodules without ever
                # pointing outside target_dir.
                self._reserve_entry()
                os.symlink("gp-refused-symlink", dest)
                self.symlinks.add(prefix)
                self.materialized.add(prefix)
                if is_root:
                    self.root_exists = True
                return True

            if obj_type == "tree":
                self._reserve_entry()
                dest.mkdir(exist_ok=False)
                self.materialized.add(prefix)
                created_any = True
                continue

            if obj_type != "blob" or mode not in ("100644", "100755"):
                return created_any

            if not is_root and self.files_exported >= MAX_EXPORT_FILES:
                return created_any

            self._reserve_entry()
            self.files_exported += 1
            if size > MAX_FILE_BYTES + 1:
                stub = b"#" * (MAX_FILE_BYTES + 1)
                if is_root or self.bytes_exported + len(stub) <= MAX_TOTAL_EXPORT_BYTES:
                    dest.write_bytes(stub)
                    self.bytes_exported += len(stub)
                else:
                    dest.write_bytes(b"#" * max(1, MAX_TOTAL_EXPORT_BYTES - self.bytes_exported))
                    self.bytes_exported = MAX_TOTAL_EXPORT_BYTES
            elif not is_root and self.bytes_exported + size > MAX_TOTAL_EXPORT_BYTES:
                remaining = max(1, MAX_TOTAL_EXPORT_BYTES - self.bytes_exported)
                dest.write_bytes(b"#" * remaining)
                self.bytes_exported = MAX_TOTAL_EXPORT_BYTES
            else:
                self._check_deadline()
                blob = self.work.run("cat-file", "blob", obj_oid)
                dest.write_bytes(blob)
                self.bytes_exported += len(blob)
                if is_root and is_leaf:
                    self.root_bytes = blob
            self.materialized.add(prefix)
            return True

        return created_any

    def materialize_local_ref(self, kind, ref):
        if not isinstance(ref, str) or not ref.startswith("./"):
            return False
        raw = ref[2:].rstrip("/")
        if not raw:
            return False
        segments = _clean_segments(raw)
        if not segments:
            return False
        rel = "/".join(segments)
        if kind == "workflow":
            return self.materialize_path(rel)
        created = self.materialize_path(rel)
        entry = self._lookup_entry(rel)
        if entry is not None and entry[1] == "tree":
            created |= self.materialize_path(f"{rel}/action.yml")
            created |= self.materialize_path(f"{rel}/action.yaml")
        return created


def _hash_local_action_trees(work, commit_oid, files, local_dependencies, diagnostics):
    """Bind the complete Git tree of every referenced local action into `files` and `local_dependencies`.

    Returns True if any local action tree violated safety constraints (symlink/submodule/limit).
    """
    file_by_path = {f["file"]: f for f in files}
    invalidated = False

    for dep in local_dependencies:
        if dep.get("kind") != "local_action":
            continue
        action_file = dep["file"]
        action_dir = action_file.rsplit("/", 1)[0] if "/" in action_file else ""
        spec = f"{commit_oid}:{action_dir}" if action_dir else f"{commit_oid}^{{tree}}"
        raw_tree_oid = work.run("rev-parse", "--verify", "--quiet", spec, missing_ok=True)
        if not raw_tree_oid:
            invalidated = True
            diagnostics.append(
                {
                    "file": action_file,
                    "line": 1,
                    "column": 1,
                    "path": "runs",
                    "key": "using",
                    "kind": "invalid",
                    "code": "action_tree_missing",
                    "reason": "local action directory tree could not be resolved at commit",
                    "capability": "actions.local-reference",
                }
            )
            continue
        tree_oid = raw_tree_oid.decode("ascii").strip()
        obj_type = work.run("cat-file", "-t", tree_oid, missing_ok=True)
        if not obj_type or obj_type.decode("ascii").strip() != "tree":
            invalidated = True
            diagnostics.append(
                {
                    "file": action_file,
                    "line": 1,
                    "column": 1,
                    "path": "runs",
                    "key": "using",
                    "kind": "invalid",
                    "code": "action_tree_invalid",
                    "reason": "local action directory is not a Git tree object",
                    "capability": "actions.local-reference",
                }
            )
            continue
        raw_listing = work.run("ls-tree", "-r", "-z", tree_oid)
        entries = []
        bad_kind = None
        for record in raw_listing.split(b"\0"):
            if not record:
                continue
            if len(entries) >= MAX_ACTION_TREE_ENTRIES:
                bad_kind = "limit"
                break
            meta, _, path_bytes = record.partition(b"\t")
            parts = meta.decode("ascii").split()
            if len(parts) < 3:
                continue
            mode, obj_type, obj_oid = parts[0], parts[1], parts[2]
            if mode == "120000":
                bad_kind = "symlink"
                break
            if mode == "160000":
                bad_kind = "submodule"
                break
            if obj_type != "blob":
                continue
            try:
                rel_entry = path_bytes.decode("utf-8")
            except UnicodeDecodeError:
                bad_kind = "encoding"
                break
            entries.append({"path": rel_entry, "mode": mode, "oid": obj_oid})

        if bad_kind is not None:
            invalidated = True
            code_map = {
                "symlink": ("action_tree_symlink", "local action directory must not contain symlinks"),
                "submodule": ("action_tree_submodule", "local action directory must not contain submodules"),
                "limit": ("action_tree_limit", f"local action directory exceeds {MAX_ACTION_TREE_ENTRIES} files"),
                "encoding": ("action_tree_encoding", "local action directory contains non-UTF-8 file paths"),
            }
            code, reason = code_map[bad_kind]
            diagnostics.append(
                {
                    "file": action_file,
                    "line": 1,
                    "column": 1,
                    "path": "runs",
                    "key": "using",
                    "kind": "invalid",
                    "code": code,
                    "reason": reason,
                    "capability": "actions.local-reference",
                }
            )
            continue

        entries.sort(key=lambda item: item["path"])
        tree_sha256 = sha256_bytes(
            canonical_json(
                {"dir": action_dir, "tree_oid": tree_oid, "entries": entries}
            ).encode("ascii")
        )
        content_entries = []
        for item in entries:
            blob_bytes = work.run("cat-file", "blob", item["oid"])
            content_entries.append({"path": item["path"], "sha256": sha256_bytes(blob_bytes)})
        content_tree_sha256 = sha256_bytes(
            canonical_json({"dir": action_dir.strip("/"), "entries": content_entries}).encode("ascii")
        )
        dep["tree_oid"] = tree_oid
        dep["tree_sha256"] = tree_sha256
        dep["content_tree_sha256"] = content_tree_sha256
        if action_file in file_by_path:
            file_by_path[action_file]["tree_oid"] = tree_oid
            file_by_path[action_file]["tree_sha256"] = tree_sha256
            file_by_path[action_file]["content_tree_sha256"] = content_tree_sha256

    return invalidated


def _bind_bundle_digests(pins):
    """Record the reviewed bundle content digest of every remote pin in the approval identity.

    Bundles can be re-registered under the same ref and commit with different bytes; binding the
    digest makes such a replacement change the fingerprint, so it needs a fresh approval.
    """
    from . import bundles as actions_bundles

    bound = []
    for pin in pins:
        entry = {"ref": pin["ref"], "commit": pin["commit"]}
        try:
            resolved = actions_bundles.resolve_remote_action(pin["ref"], expected_commit=pin["commit"])
        except Problem:
            pass
        else:
            entry["content_sha256"] = resolved["content_sha256"]
        bound.append(entry)
    return bound


def _approval_ceiling(preview):
    from . import grants

    job_specs = [jp.get("permissions") for jp in preview.get("job_plans") or []]
    try:
        return grants.approval_ceiling(preview.get("workflow_permissions"), job_specs)
    except Problem:
        # The scheduler rejects the same unsupported permission map with a precise error.
        return {"contents": "read"}


def compute_digests(path, files, pins, triggers, runner_pools, max_permissions):
    """Compute graph_sha256 and source-commit-independent approval_fingerprint."""
    norm_files = sorted(
        [
            {
                "file": f["file"],
                "sha256": f["sha256"],
                "bytes": f["bytes"],
                **({"tree_sha256": f["tree_sha256"]} if f.get("tree_sha256") else {}),
            }
            for f in files
        ],
        key=lambda x: x["file"],
    )
    norm_pins = sorted(
        [
            {
                "ref": p["ref"],
                "commit": p["commit"],
                **({"content_sha256": p["content_sha256"]} if p.get("content_sha256") else {}),
            }
            for p in pins
        ],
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


def _run_preview(node_bin, script, tmp_dir, workflow_path, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0.1:
        raise Unavailable("Actions validator timed out")
    try:
        done = subprocess.run(
            [node_bin, script, tmp_dir, workflow_path],
            capture_output=True,
            timeout=remaining,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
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
    return report


def validate_at_commit(work, ref, path):
    """Validate one workflow path at ref/oid in a bare Git repository (outside SQL).

    Returns a structured validation dict with `executable: False`.
    """
    workflow_path = check_workflow_path(path)
    commit_oid = resolve_commit(work, ref)
    node_bin, script = _validator_command()
    total_deadline = time.monotonic() + VALIDATOR_TIMEOUT_SECONDS

    with tempfile.TemporaryDirectory(prefix="gp-actions-val-") as tmp:
        os.chmod(tmp, 0o700)
        exporter = _ClosureExporter(work, commit_oid, tmp)
        exporter.materialize_path(workflow_path, is_root=True)
        if not exporter.root_exists:
            raise Problem(404, "workflow_not_found", f"{workflow_path} does not exist at {commit_oid}.")

        report = _run_preview(node_bin, script, tmp, workflow_path, total_deadline)
        attempted_refs = set()
        for _ in range(MAX_CLOSURE_PASSES):
            diags = report.get("diagnostics") or []
            if any(d.get("capability") == "validation.limits" for d in diags):
                break
            local_refs = (report.get("preview") or {}).get("local_references") or []
            added = False
            for item in local_refs:
                ref_key = (item.get("kind"), item.get("ref"))
                if ref_key in attempted_refs:
                    continue
                attempted_refs.add(ref_key)
                if exporter.materialize_local_ref(item.get("kind"), item.get("ref")):
                    added = True
            if not added:
                break
            report = _run_preview(node_bin, script, tmp, workflow_path, total_deadline)

        root_bytes = exporter.root_bytes

    status = report.get("status")
    if status not in ("valid", "invalid", "unsupported"):
        raise Unavailable("Actions validator returned unknown status")

    files = report.get("files") or []
    pins = list(report.get("pins") or [])
    diagnostics = list(report.get("diagnostics") or [])
    preview = report.get("preview") or {}

    # Promote remote actions that have an approved immutable ActionBundle in the local registry.
    if diagnostics:
        from . import bundles as actions_bundles

        remaining_diags = []
        seen_pin_refs = {p.get("ref") for p in pins}
        promoted_any = False
        for diag in diagnostics:
            reason = str(diag.get("reason") or "")
            if (
                diag.get("kind") == "unsupported"
                and "has no reviewed pin" in reason
            ):
                uses_ref = reason.split(" has no reviewed pin", 1)[0].strip()
                try:
                    resolved = actions_bundles.resolve_remote_action(uses_ref)
                except Problem:
                    remaining_diags.append(diag)
                else:
                    promoted_any = True
                    if uses_ref not in seen_pin_refs:
                        pins.append({"ref": uses_ref, "commit": resolved["resolved_commit"]})
                        seen_pin_refs.add(uses_ref)
            else:
                remaining_diags.append(diag)
        if promoted_any:
            diagnostics = remaining_diags
            if any(d.get("kind") == "invalid" for d in diagnostics):
                status = "invalid"
            elif any(d.get("kind") == "unsupported" for d in diagnostics):
                status = "unsupported"
            else:
                status = "valid"
    pins = _bind_bundle_digests(pins)
    triggers = preview.get("triggers") or []
    runner_pools = preview.get("runner_pools") or []
    max_permissions = _approval_ceiling(preview)
    limits = preview.get("limits") or {}
    jobs = preview.get("jobs") or []
    dispatch_inputs = preview.get("dispatch_inputs") or {}
    trigger_configs = preview.get("trigger_configs") or {}
    job_plans = preview.get("job_plans") or []
    local_dependencies = preview.get("local_dependencies") or []

    if _hash_local_action_trees(work, commit_oid, files, local_dependencies, diagnostics):
        status = "invalid"

    root_sha256 = sha256_bytes(root_bytes) if root_bytes is not None else ""
    graph_sha256, approval_fingerprint = compute_digests(
        workflow_path, files, pins, triggers, runner_pools, max_permissions
    )

    return {
        "version": 1,
        "executable": False,
        "engine_revision": manifest.ENGINE_REVISION,
        "path": workflow_path,
        "workflow_name": preview.get("workflow_name") or workflow_path,
        "workflow_permissions": preview.get("workflow_permissions"),
        "workflow_concurrency": preview.get("workflow_concurrency"),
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
        "trigger_configs": trigger_configs,
        "runner_pools": runner_pools,
        "max_permissions": max_permissions,
        "jobs": jobs,
        "dispatch_inputs": dispatch_inputs,
        "job_plans": job_plans,
        "action_references": preview.get("action_references") or {},
        "called_workflows": preview.get("called_workflows") or {},
        "limits": limits,
        "diagnostics": diagnostics,
    }
