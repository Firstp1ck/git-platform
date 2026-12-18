"""Exclusive owner of reviewed local/mirrored ActionBundle resolution and digest verification (M4).

Never downloads arbitrary remote actions on workers. Every remote `owner/repo[/path]@ref`
must resolve through an approved ActionBundle with verified commit SHA and content SHA-256
using documented precedence (full commit SHA -> tag -> branch). Local `./...` actions are
re-hashed after checkout to reject unreviewed or modified bytes.
"""

import hashlib
import io
import os
import re
import tarfile
from pathlib import Path

from ..errors import Problem, invalid
from ..models import ACTION_BUNDLE_REF_KINDS, ACTION_BUNDLE_RUNTIMES, ActionBundle
from . import validator

COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
REPO_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}\Z")
REF_SAFE_RE = re.compile(r"^[A-Za-z0-9._/@+-]{1,128}\Z")
MAX_ARCHIVE_FILES = 4096
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


def parse_action_ref(uses):
    """Parse `./local/path` or `owner/repo[/subpath]@ref` into a normalized descriptor."""
    if not isinstance(uses, str) or not uses.strip() or "\0" in uses or "\\" in uses:
        raise invalid("Invalid action uses reference.")
    raw = uses.strip()
    if raw.startswith("docker://"):
        return {"kind": "docker", "image": raw.removeprefix("docker://")}
    if raw.startswith("./"):
        rel = raw[2:].strip("/")
        parts = [p for p in rel.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            raise invalid("Local action path cannot escape the repository root.")
        return {"kind": "local", "path": "/".join(parts)}
    if "@" not in raw:
        raise invalid("Remote action reference must include @ref.")
    lhs, _, ref = raw.partition("@")
    if not ref or not REF_SAFE_RE.fullmatch(ref) or ".." in ref:
        raise invalid("Invalid remote action ref.")
    segs = lhs.split("/")
    if len(segs) < 2 or not REPO_SEG_RE.fullmatch(segs[0]) or not REPO_SEG_RE.fullmatch(segs[1]):
        raise invalid("Remote action must specify owner/repo[@ref].")
    subparts = segs[2:]
    if any(not p or p in (".", "..") for p in subparts):
        raise invalid("Invalid subpath in remote action reference.")
    return {
        "kind": "remote",
        "owner": segs[0],
        "repo": segs[1],
        "repository": f"{segs[0]}/{segs[1]}",
        "subpath": "/".join(subparts),
        "ref": ref,
    }


def verify_archive_bytes(archive_bytes):
    """Validate a `.tar.gz` action bundle has only regular files/dirs inside bounds and return SHA-256."""
    if not isinstance(archive_bytes, (bytes, bytearray)) or not archive_bytes:
        raise invalid("Action bundle archive bytes must be non-empty.")
    if len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise invalid("Action bundle archive exceeds byte limit.")
    file_count = 0
    total_unpacked = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise invalid("Action bundle archive must not contain links or special files.")
                if not (member.isreg() or member.isdir()):
                    raise invalid("Action bundle archive contains unsupported entry type.")
                name = member.name
                if name.startswith("/") or "\\" in name or "\0" in name:
                    raise invalid("Action bundle archive contains unsafe path.")
                parts = [p for p in name.split("/") if p not in ("", ".")]
                if any(p == ".." for p in parts):
                    raise invalid("Action bundle archive contains path traversal.")
                if member.isreg():
                    file_count += 1
                    total_unpacked += max(0, int(member.size))
                    if file_count > MAX_ARCHIVE_FILES or total_unpacked > MAX_ARCHIVE_BYTES:
                        raise invalid("Action bundle exceeds file or unpacked byte bounds.")
    except tarfile.TarError as exc:
        raise invalid(f"Invalid action bundle tar.gz archive: {exc}") from exc
    return hashlib.sha256(archive_bytes).hexdigest()


def pack_files_tar_gz(files_map, *, root_prefix="action"):
    """Build a deterministic `.tar.gz` archive from `{rel_path: bytes|str}` for testing and local bundles."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.USTAR_FORMAT) as tf:
        for rel in sorted(files_map):
            data = files_map[rel]
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            info = tarfile.TarInfo(name=f"{root_prefix}/{rel.lstrip('/')}")
            info.size = len(raw)
            info.mode = 0o755 if rel.endswith(".sh") else 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def register_bundle(
    *,
    repository,
    requested_ref,
    resolved_commit,
    archive_bytes,
    subpath="",
    ref_kind="commit",
    runtime="node20",
    license_name="MIT",
    reviewed_by=None,
    approved=True,
):
    """Register or update a reviewed immutable ActionBundle after strict archive verification."""
    if not isinstance(repository, str) or "/" not in repository:
        raise invalid("repository must be owner/name.")
    if ref_kind not in ACTION_BUNDLE_REF_KINDS:
        raise invalid(f"Unsupported ref_kind {ref_kind!r}.")
    if runtime not in ACTION_BUNDLE_RUNTIMES:
        raise invalid(f"Unsupported runtime {runtime!r}.")
    if not isinstance(resolved_commit, str) or not COMMIT_RE.fullmatch(resolved_commit):
        raise invalid("resolved_commit must be a 40-hex lowercase SHA-1.")
    if ref_kind == "commit" and requested_ref != resolved_commit:
        raise invalid("Commit-pinned bundle must match requested_ref == resolved_commit.")

    content_sha256 = verify_archive_bytes(archive_bytes)
    bundle, _ = ActionBundle.objects.update_or_create(
        repository=repository,
        subpath=subpath.strip("/"),
        requested_ref=requested_ref,
        ref_kind=ref_kind,
        defaults={
            "resolved_commit": resolved_commit,
            "content_sha256": content_sha256,
            "runtime": runtime,
            "license_name": license_name,
            "archive_bytes": bytes(archive_bytes),
            "approved": bool(approved),
            "reviewed_by": reviewed_by,
        },
    )
    return bundle


def resolve_remote_action(uses_ref, *, expected_commit=None, expected_digest=None):
    """Resolve `owner/repo[/subpath]@ref` with documented precedence (commit -> tag -> branch).

    Fails closed if unreviewed, unapproved, or if commit/digest moved since approval.
    """
    parsed = parse_action_ref(uses_ref)
    if parsed["kind"] != "remote":
        raise invalid("Expected a remote owner/repo[/subpath]@ref action reference.")

    repo_name = parsed["repository"]
    subpath = parsed["subpath"]
    ref = parsed["ref"]

    # Documented precedence: full 40-hex commit SHA -> exact tag -> branch
    precedence = ("commit", "tag", "branch") if COMMIT_RE.fullmatch(ref) else ("tag", "branch")
    bundle = None
    for kind in precedence:
        candidate = (
            ActionBundle.objects.filter(
                repository=repo_name,
                subpath=subpath,
                requested_ref=ref,
                ref_kind=kind,
            )
            .order_by("-id")
            .first()
        )
        if candidate is not None:
            bundle = candidate
            break

    if bundle is None:
        raise Problem(
            409,
            "actions_bundle_unreviewed",
            f"Remote action {uses_ref!r} is not present in the reviewed local bundle registry.",
        )
    if not bundle.approved:
        raise Problem(
            409,
            "actions_bundle_unapproved",
            f"Remote action {uses_ref!r} is disabled or awaiting owner review.",
        )
    actual_sha = hashlib.sha256(bytes(bundle.archive_bytes)).hexdigest()
    if actual_sha != bundle.content_sha256:
        raise Problem(
            500,
            "actions_bundle_corrupt",
            f"Stored action bundle {uses_ref!r} failed SHA-256 integrity verification.",
        )
    if expected_commit and bundle.resolved_commit != expected_commit:
        raise Problem(
            409,
            "actions_pin_moved",
            f"Action {uses_ref!r} moved from approved commit {expected_commit} to {bundle.resolved_commit}.",
        )
    if expected_digest and bundle.content_sha256 != expected_digest:
        raise Problem(
            409,
            "actions_digest_mismatch",
            f"Action {uses_ref!r} content digest changed since approval.",
        )
    return {
        "bundle_id": bundle.pk,
        "uses": uses_ref,
        "repository": bundle.repository,
        "subpath": bundle.subpath,
        "requested_ref": bundle.requested_ref,
        "ref_kind": bundle.ref_kind,
        "resolved_commit": bundle.resolved_commit,
        "content_sha256": bundle.content_sha256,
        "runtime": bundle.runtime,
        "license": bundle.license_name,
    }


def hash_workspace_action_dir(workspace_root, rel_dir):
    """Compute a deterministic SHA-256 over a checked-out local action directory (no symlinks/escapes)."""
    ws = Path(workspace_root).resolve()
    target = (ws / rel_dir).resolve()
    if not target.is_relative_to(ws) or not target.is_dir():
        raise Problem(409, "actions_local_missing", f"Local action directory {rel_dir!r} is missing.")

    entries = []
    for root, dirs, files in os.walk(target, followlinks=False):
        dirs.sort()
        files.sort()
        root_p = Path(root)
        for d in dirs:
            dp = root_p / d
            if dp.is_symlink():
                raise Problem(409, "actions_local_symlink", "Local action directory contains a symlink.")
        for fname in files:
            fp = root_p / fname
            if fp.is_symlink() or not fp.is_file():
                raise Problem(409, "actions_local_symlink", "Local action directory contains non-regular file.")
            rel_entry = fp.relative_to(target).as_posix()
            raw = fp.read_bytes()
            entries.append({"path": rel_entry, "sha256": hashlib.sha256(raw).hexdigest()})
            if len(entries) > MAX_ARCHIVE_FILES:
                raise Problem(409, "actions_local_limit", "Local action directory exceeds file limit.")

    entries.sort(key=lambda item: item["path"])
    return validator.sha256_bytes(
        validator.canonical_json({"dir": rel_dir.strip("/"), "entries": entries}).encode("ascii")
    )
