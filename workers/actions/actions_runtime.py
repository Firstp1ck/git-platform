"""Stdlib-only M4 action runtime: bundle verification, local re-hashing, JS/composite lifecycle,
workflow commands (annotations, matchers, groups, masks, truncation), and egress gateway.
"""

import hashlib
import heapq
import io
import json
import os
import posixpath
import re
import resource
import subprocess
import sys
import tarfile
import tempfile
import threading
import socketserver
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

LFS_ROUTE = re.compile(r"/_actions/sources/[1-9][0-9]{0,18}/snapshot\.git/info/lfs/objects/(batch|[0-9a-f]{64})")
MAX_LFS_BATCH_BYTES = 1024**2
MAX_SOURCE_REPLY_BYTES = 64 * 1024 * 1024
# Jobs mint these after the worker receives its initial set of masks.
SOURCE_TOKEN_RE = re.compile(r"gpsrc1_[0-9a-f]{96}")
MAX_ARCHIVE_FILES = 4096
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_VALUE_BYTES = 64 * 1024
MAX_COMPOSITE_DEPTH = 8
MAX_NESTED_ACTION_CALLS = 256
BLOCKED_EXTERNAL_HOSTS = frozenset(
    {"github.com", "api.github.com", "raw.githubusercontent.com", "uploads.github.com", "objects.githubusercontent.com"}
)
# Paths the gateway forwards to the control plane. The results clients resolve `/twirp/...`
# against ACTIONS_RESULTS_URL as an absolute path, so it cannot live under `/_actions/`.
FORWARDED_PREFIXES = ("/_actions/", "/twirp/")
RELAYED_HEADERS = frozenset((
    "content-type", "x-content-sha256", "link", "x-ratelimit-limit", "x-ratelimit-remaining", "x-bundle-sha256",
    "content-range", "accept-ranges", "etag", "x-ms-blob-type", "x-ms-error-code",
    # download-artifact v8 names raw files from the disposition; the other two keep a job's
    # bytes a download if a browser opens the URL.
    "content-disposition", "content-security-policy", "x-content-type-options",
))
TRANSFER_PREFIXES = ("/_actions/runtime/blob/", "/_actions/runtime/cache/")
SIGNED_URL_FIELDS = ("signed_upload_url", "signed_url", "signed_download_url")


class _RelayTransferRedirects(HTTPRedirectHandler):
    """Follow ordinary redirects, but hand a redirect to a signed transfer URL to the client:
    download-artifact disables redirects and fails unless it sees the 302 itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).path.startswith(TRANSFER_PREFIXES):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)
WORKFLOW_CMD_RE = re.compile(r"^\s*::([^:]+)::(.*)$")
# Workflow-supplied problem-matcher regexes run in a separate, killable process so a pathological
# pattern cannot stall the supervisor.
MATCHER_TIMEOUT_SECONDS = 2.0
MATCHER_MEMORY_BYTES = 512 * 1024 * 1024
MAX_MATCHER_LINES = 5000
MAX_MATCHER_LINE_CHARS = 4096

_MATCHER_EVAL_PY = r"""
import json, re, sys
doc = json.load(sys.stdin)
compiled = []
for snap in doc["snapshots"]:
    owners = []
    for owner, pats in snap:
        owners.append((owner, [(re.compile(p["regexp"]), p) for p in pats]))
    compiled.append(owners)
out = []
for idx, line in doc["lines"]:
    for owner, pats in compiled[idx]:
        for rx, p in pats:
            m = rx.search(line)
            if not m:
                continue
            def grp(i):
                if isinstance(i, int) and 1 <= i <= (m.lastindex or 0):
                    return m.group(i) or ""
                return ""
            out.append({
                "owner": owner, "line_text": line, "file": grp(p.get("file")), "line": grp(p.get("line")),
                "col": grp(p.get("column")), "severity": grp(p.get("severity")), "message": grp(p.get("message")),
            })
json.dump(out, sys.stdout)
"""


def _limit_matcher_process():
    resource.setrlimit(resource.RLIMIT_AS, (MATCHER_MEMORY_BYTES, MATCHER_MEMORY_BYTES))
    cpu = int(MATCHER_TIMEOUT_SECONDS) + 1
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def reviewed_child(plan, parent, uses):
    """Match a literal edge in the immutable plan before touching the workspace or bundle store."""
    edges = plan.get("composite_actions")
    if (
        parent.get("action_kind") != "local"
        or not parent.get("expected_content_sha256")
        or not isinstance(edges, dict)
    ):
        return None
    children = edges.get(parent["local_path"])
    child = children.get(uses) if isinstance(children, dict) else None
    if not isinstance(child, dict) or child.get("uses") != uses:
        return None
    if uses.startswith("./"):
        parts = [part for part in uses[2:].split("/") if part]
        if not parts or any(part in (".", "..") for part in parts):
            return None
        if child.get("action_kind") != "local" or child.get("local_path") != "/".join(parts):
            return None
        digest = child.get("expected_content_sha256")
    else:
        resolved = child.get("resolved_action")
        if child.get("action_kind") != "remote" or not isinstance(resolved, dict):
            return None
        path, _, ref = uses.partition("@")
        parts = path.split("/")
        if not ref or len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
            return None
        if (
            resolved.get("uses") != uses
            or resolved.get("repository") != "/".join(parts[:2])
            or resolved.get("subpath") != "/".join(parts[2:])
            or resolved.get("requested_ref") != ref
            or not isinstance(resolved.get("resolved_commit"), str)
            or not re.fullmatch("[0-9a-f]{40}", resolved["resolved_commit"])
            or (resolved.get("ref_kind") == "commit" and ref != resolved["resolved_commit"])
        ):
            return None
        digest = resolved.get("content_sha256")
    if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
        return child
    return None


def hash_workspace_action_dir(workspace_root, rel_dir):
    """Recompute deterministic SHA-256 over a checked-out local action directory (rejecting symlinks/escapes)."""
    ws = Path(workspace_root).resolve()
    target = (ws / rel_dir).resolve()
    if not target.is_relative_to(ws) or not target.is_dir():
        raise ValueError(f"actions_local_missing: {rel_dir}")
    entries = []
    for root, dirs, files in os.walk(target, followlinks=False):
        dirs.sort()
        files.sort()
        root_p = Path(root)
        for d in dirs:
            if (root_p / d).is_symlink():
                raise ValueError("actions_local_symlink")
        for fname in files:
            fp = root_p / fname
            if fp.is_symlink() or not fp.is_file():
                raise ValueError("actions_local_symlink")
            rel_entry = fp.relative_to(target).as_posix()
            entries.append({"path": rel_entry, "sha256": hashlib.sha256(fp.read_bytes()).hexdigest()})
            if len(entries) > MAX_ARCHIVE_FILES:
                raise ValueError("actions_local_limit")
    entries.sort(key=lambda item: item["path"])
    return hashlib.sha256(
        canonical_json({"dir": rel_dir.strip("/"), "entries": entries}).encode("ascii")
    ).hexdigest()


def verify_and_extract_bundle(archive_bytes, expected_sha256, dest_dir):
    """Verify exact SHA-256 of an action .tar.gz bundle and extract regular files safely."""
    actual = hashlib.sha256(archive_bytes).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"actions_bundle_digest_mismatch: expected {expected_sha256}, got {actual}")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    file_count = 0
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError("actions_bundle_unsafe_entry")
            if not (member.isreg() or member.isdir()):
                continue
            raw_name = member.name
            if raw_name.startswith("/") or "\\" in raw_name or "\0" in raw_name:
                raise ValueError("actions_bundle_unsafe_path")
            parts = [p for p in raw_name.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                raise ValueError("actions_bundle_traversal")
            # Strip single top-level directory prefix (GitHub archive convention)
            if len(parts) <= 1:
                continue
            rel = Path(*parts[1:])
            target = (dest / rel).resolve()
            if not target.is_relative_to(dest.resolve()):
                raise ValueError("actions_bundle_escape")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            total_bytes += max(0, int(member.size))
            if file_count > MAX_ARCHIVE_FILES or total_bytes > MAX_ARCHIVE_BYTES:
                raise ValueError("actions_bundle_limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            fobj = tf.extractfile(member)
            if fobj is not None:
                data = fobj.read()
                target.write_bytes(data)
                if member.mode & 0o111:
                    os.chmod(target, 0o755)
    return dest


def fetch_verified_bundle(runtime_base_url, transfer_token, expected_sha256, dest_dir, *, timeout=15.0):
    """Download a reviewed bundle by digest from the local runtime endpoint and verify SHA-256."""
    url = f"{runtime_base_url.rstrip('/')}/_actions/runtime/bundles/{expected_sha256}"
    opener = build_opener(ProxyHandler({}))
    req = Request(url, headers={"Authorization": f"Bearer {transfer_token}"}, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError("actions_bundle_limit")
    return verify_and_extract_bundle(data, expected_sha256, dest_dir)


def _unescape_data(s):
    return (
        s.replace("%0D", "\r")
        .replace("%0d", "\r")
        .replace("%0A", "\n")
        .replace("%0a", "\n")
        .replace("%25", "%")
    )


def _unescape_prop(s):
    return (
        _unescape_data(s)
        .replace("%3A", ":")
        .replace("%3a", ":")
        .replace("%2C", ",")
        .replace("%2c", ",")
    )


def bounded_output_value(value, *, name=None, truncated_keys=None):
    encoded = value.encode("utf-8")
    if len(encoded) > MAX_OUTPUT_VALUE_BYTES:
        if truncated_keys is not None:
            truncated_keys.append(name)
        return encoded[:MAX_OUTPUT_VALUE_BYTES].decode("utf-8", errors="ignore") + "...[truncated]"
    return value


def parse_kv_file_bounded(text):
    """Parse GITHUB_ENV / GITHUB_OUTPUT / GITHUB_STATE with multiline heredoc support and truncation bounds."""
    result = {}
    truncated_keys = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line:
            continue
        eq_pos = line.find("=")
        hd_pos = line.find("<<")
        is_heredoc = hd_pos >= 0 and (eq_pos < 0 or hd_pos < eq_pos)
        if is_heredoc:
            name = line[:hd_pos].strip()
            delim = line[hd_pos + 2 :].strip()
            buf = []
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            if i < len(lines) and lines[i] == delim:
                i += 1
            val = "\n".join(buf)
        elif eq_pos > 0:
            name = line[:eq_pos].strip()
            val = line[eq_pos + 1 :]
        else:
            continue
        if not name:
            continue
        result[name] = bounded_output_value(val, name=name, truncated_keys=truncated_keys)
    return result, truncated_keys


class WorkflowCommandProcessor:
    """Process stdout workflow commands (masks, annotations, matchers, groups, stop-commands, state)."""

    def __init__(self, masks=None, workspace_root=None, file_reader=None):
        self.file_reader = file_reader
        self.masks = set()
        for secret in masks or ():
            self.add_mask(secret)
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        # Job-scoped like the runner: stop-commands, matchers and masks persist across steps.
        self.stop_token = None
        self.matchers = {}  # owner -> list[{regexp, file, line, column, severity, message}]
        self._matcher_version = 0
        self.begin_step()

    def begin_step(self):
        """Reset the per-step results while keeping job-scoped command state."""
        self.annotations = []
        self.groups = []
        self.states = {}
        self.outputs = {}
        self.envs = {}
        self.paths = []

    def add_mask(self, value):
        """Mask `value` and each of its lines, since logs are masked one line at a time."""
        if not value:
            return
        self.masks.add(value)
        for line in str(value).splitlines():
            line = line.rstrip("\r")
            if line.strip():
                self.masks.add(line)

    def mask_text(self, text):
        if not SOURCE_TOKEN_RE.search(text):
            for secret in sorted(self.masks, key=len, reverse=True):
                if secret:
                    text = text.replace(secret, "***")
            return text

        # A mask can straddle a grant boundary. Match both on the original
        # text so replacing either first cannot expose part of the other.
        def occurrences(secret):
            start = text.find(secret)
            while start >= 0:
                yield start, start + len(secret)
                start = text.find(secret, start + 1)

        grants = (match.span() for match in SOURCE_TOKEN_RE.finditer(text))
        masks = (occurrences(secret) for secret in self.masks if secret)
        parts = []
        end = 0
        for left, right in heapq.merge(grants, *masks):
            if left >= end:
                parts.extend((text[end:left], "***"))
            end = max(end, right)
        parts.append(text[end:])
        return "".join(parts)

    def _read_matcher_text(self, rel_or_abs):
        if self.file_reader is not None:
            return self.file_reader(rel_or_abs)
        if not self.workspace_root:
            return None
        p = Path(rel_or_abs)
        p = (self.workspace_root / p).resolve() if not p.is_absolute() else p.resolve()
        if not p.is_relative_to(self.workspace_root) or not p.is_file():
            return None
        return p.read_text(encoding="utf-8")[:65536]

    def _load_matcher_file(self, rel_or_abs):
        try:
            text = self._read_matcher_text(rel_or_abs)
            if text is None:
                return
            doc = json.loads(text[:65536])
        except (OSError, ValueError, UnicodeDecodeError):
            return
        if not isinstance(doc, dict):
            return
        for entry in doc.get("problemMatcher") or []:
            owner = str(entry.get("owner") or "").strip()
            patterns = entry.get("pattern") or []
            if not owner or not isinstance(patterns, list):
                continue
            compiled = []
            for pat in patterns[:8]:
                rx = pat.get("regexp")
                if not isinstance(rx, str) or len(rx) > 512:
                    continue
                try:
                    re.compile(rx)
                except re.error:
                    continue
                compiled.append(
                    {
                        "regexp": rx,
                        **{
                            k: pat.get(k) if isinstance(pat.get(k), int) else None
                            for k in ("file", "line", "column", "severity", "message")
                        },
                    }
                )
            if compiled:
                self.matchers[owner] = compiled
                self._matcher_version += 1

    def _evaluate_matchers(self, snapshots, pending):
        """Run problem matchers over `pending` `(snapshot_index, line)` pairs in a bounded subprocess."""
        if not pending:
            return
        dropped = max(0, len(pending) - MAX_MATCHER_LINES)
        payload = json.dumps(
            {
                "snapshots": snapshots,
                "lines": [[idx, line[:MAX_MATCHER_LINE_CHARS]] for idx, line in pending[:MAX_MATCHER_LINES]],
            }
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", "-c", _MATCHER_EVAL_PY],
                input=payload,
                capture_output=True,
                text=True,
                timeout=MATCHER_TIMEOUT_SECONDS,
                preexec_fn=_limit_matcher_process,
                check=False,
            )
            matches = json.loads(proc.stdout) if proc.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            matches = None
        if matches is None:
            self.annotations.append(
                {
                    "level": "warning",
                    "message": "Problem matcher evaluation exceeded its time or memory limit; matches were dropped.",
                    "file": "",
                    "line": "",
                    "col": "",
                    "matcher": "",
                }
            )
            return
        for hit in matches:
            severity = (hit.get("severity") or "error").lower()
            if severity not in ("error", "warning", "notice"):
                severity = "error"
            self.annotations.append(
                {
                    "level": severity,
                    "message": self.mask_text(hit.get("message") or hit.get("line_text") or ""),
                    "file": self.mask_text(hit.get("file") or ""),
                    "line": self.mask_text(str(hit.get("line") or "")),
                    "col": self.mask_text(str(hit.get("col") or "")),
                    "matcher": self.mask_text(hit.get("owner") or ""),
                }
            )
        if dropped:
            self.annotations.append(
                {
                    "level": "notice",
                    "message": f"Problem matchers skipped {dropped} lines beyond the per-step limit.",
                    "file": "",
                    "line": "",
                    "col": "",
                    "matcher": "",
                }
            )

    def process_output(self, raw_output):
        rendered = []
        snapshots = []
        pending = []
        snapshot_key = None
        for raw_line in raw_output.splitlines():
            m = WORKFLOW_CMD_RE.match(raw_line)
            if m:
                header = m.group(1)
                value = _unescape_data(m.group(2))
                if self.stop_token is not None:
                    if header.strip() == self.stop_token and not value:
                        self.stop_token = None
                        continue
                else:
                    cmd, _, props_str = header.strip().partition(" ")
                    cmd = cmd.lower()
                    props = {}
                    if props_str.strip():
                        for part in props_str.split(","):
                            if "=" in part:
                                pk, _, pv = part.partition("=")
                                props[pk.strip().lower()] = _unescape_prop(pv.strip())

                    if cmd == "stop-commands" and value:
                        self.stop_token = value
                        continue
                    if cmd == "add-mask":
                        self.add_mask(value)
                        continue
                    if cmd == "group":
                        self.groups.append(self.mask_text(value))
                        rendered.append(f"##[group]{self.mask_text(value)}")
                        continue
                    if cmd == "endgroup":
                        rendered.append("##[endgroup]")
                        continue
                    if cmd in ("error", "warning", "notice"):
                        self.annotations.append(
                            {
                                "level": cmd,
                                "message": self.mask_text(value),
                                "file": self.mask_text(props.get("file", "")),
                                "line": self.mask_text(props.get("line", "")),
                                "col": self.mask_text(props.get("col", "")),
                                "title": self.mask_text(props.get("title", "")),
                            }
                        )
                        rendered.append(self.mask_text(raw_line))
                        continue
                    if cmd == "debug":
                        rendered.append(f"##[debug]{self.mask_text(value)}")
                        continue
                    if cmd == "add-matcher" and value:
                        self._load_matcher_file(value)
                        continue
                    if cmd == "remove-matcher":
                        owner = props.get("owner") or value
                        if self.matchers.pop(owner, None) is not None:
                            self._matcher_version += 1
                        continue
                    if cmd == "save-state" and props.get("name"):
                        self.states[props["name"]] = value
                        continue
                    if cmd == "set-output" and props.get("name"):
                        self.outputs[props["name"]] = value
                        continue
                    if cmd == "set-env" and props.get("name"):
                        self.envs[props["name"]] = value
                        continue
                    if cmd == "add-path" and value:
                        self.paths.append(value)
                        continue

            masked_line = self.mask_text(raw_line)
            if self.matchers:
                if self._matcher_version != snapshot_key:
                    snapshots.append([[owner, pats] for owner, pats in self.matchers.items()])
                    snapshot_key = self._matcher_version
                pending.append((len(snapshots) - 1, masked_line))
            rendered.append(masked_line)
        self._evaluate_matchers(snapshots, pending)
        return ("\n".join(rendered) + ("\n" if raw_output.endswith("\n") else "")) if rendered else ""


def parse_action_yaml_simple(text):
    """Parse action.yml / action.yaml using stdlib-only indentation parser or Node yaml if present."""
    # Prefer node + repo yaml if available? Keep 100% stdlib-only deterministic parser for standard action.yml!
    lines = text.splitlines()
    data = {"inputs": {}, "outputs": {}, "runs": {"steps": []}}
    section = None
    cur_item = None
    in_runs_steps = False
    cur_step = None
    in_step_submap = None

    def _unquote(v):
        v = v.strip()
        if len(v) >= 2 and ((v[0] == "'" and v[-1] == "'") or (v[0] == '"' and v[-1] == '"')):
            return v[1:-1]
        return v

    def _step_value(key, raw):
        # A comment follows whitespace outside the scalar. A quoted path can contain " #".
        if key == "uses":
            if raw.startswith(("'", '"')):
                match = re.fullmatch(r"""('(?:[^']|'')*'|"(?:[^"\\]|\\.)*")[ \t]+#.*""", raw)
                if match:
                    raw = match[1]
            else:
                raw = re.split(r"(?<=[ \t])#", raw, maxsplit=1)[0]
        return _unquote(raw)

    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_runs_steps = False
            cur_step = None
            cur_item = None
            in_step_submap = None
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = _unquote(val)
            if key in ("inputs", "outputs", "runs"):
                section = key
            else:
                section = None
                data[key] = val
            continue

        if section in ("inputs", "outputs"):
            if indent == 2 and ":" in stripped:
                key, _, _ = stripped.partition(":")
                cur_item = key.strip()
                data[section][cur_item] = {}
            elif indent >= 4 and cur_item and ":" in stripped:
                sk, _, sv = stripped.partition(":")
                data[section][cur_item][sk.strip()] = _unquote(sv)
            continue

        if section == "runs":
            if indent == 2 and ":" in stripped:
                in_step_submap = None
                sk, _, sv = stripped.partition(":")
                sk = sk.strip()
                sv = _unquote(sv)
                if sk == "steps":
                    in_runs_steps = True
                else:
                    in_runs_steps = False
                    data["runs"][sk] = sv
            elif in_runs_steps:
                if stripped.startswith("- "):
                    cur_step = {"env": {}, "with": {}}
                    data["runs"]["steps"].append(cur_step)
                    in_step_submap = None
                    rest = stripped[2:].strip()
                    if ":" in rest:
                        fk, _, fv = rest.partition(":")
                        fk = fk.strip()
                        fv_raw = fv.strip()
                        if fv_raw in ("|", ">", "|-", ">-"):
                            block = []
                            base_ind = indent + 4
                            while i < len(lines):
                                nl = lines[i]
                                if nl.strip() == "":
                                    block.append("")
                                    i += 1
                                    continue
                                nind = len(nl) - len(nl.lstrip(" "))
                                if nind >= base_ind or nind > indent + 1:
                                    block.append(nl[min(nind, base_ind) :])
                                    i += 1
                                else:
                                    break
                            cur_step[fk] = "\n".join(block)
                        else:
                            cur_step[fk] = _step_value(fk, fv_raw)
                elif cur_step is not None and ":" in stripped:
                    fk, _, fv = stripped.partition(":")
                    fk = fk.strip()
                    fv_raw = fv.strip()
                    if indent >= 8 and in_step_submap in ("env", "with"):
                        cur_step[in_step_submap][fk] = _unquote(fv_raw)
                    elif fk in ("env", "with") and not fv_raw:
                        in_step_submap = fk
                    else:
                        in_step_submap = None
                        if fv_raw in ("|", ">", "|-", ">-"):
                            block = []
                            block_indent = None
                            while i < len(lines):
                                nl = lines[i]
                                if nl.strip() == "":
                                    block.append("")
                                    i += 1
                                    continue
                                nind = len(nl) - len(nl.lstrip(" "))
                                if nind > indent:
                                    if block_indent is None:
                                        block_indent = nind
                                    block.append(nl[min(nind, block_indent) :])
                                    i += 1
                                else:
                                    break
                            cur_step[fk] = "\n".join(block)
                        else:
                            cur_step[fk] = _step_value(fk, fv_raw)
    return data


def load_action_metadata(action_dir):
    d = Path(action_dir)
    for fname in ("action.yml", "action.yaml"):
        p = d / fname
        if p.is_file():
            return parse_action_yaml_simple(p.read_text(encoding="utf-8"))
    raise ValueError(f"actions_missing_metadata: {action_dir}")


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _local_lfs_batch(data, path, origin, local):
    # Accept only our control plane's download and unavailable-object shapes.
    # Exact comparison also excludes URL credentials, escapes, queries and fragments.
    # Match the server's configured HTTPS origin while keeping the supplied href exact.
    parsed = urlsplit(origin)
    if parsed.scheme == "https":
        origin = parsed._replace(netloc=parsed.netloc.lower().removesuffix(":443")).geturl()
    payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(payload, dict) or payload.keys() != {"transfer", "objects"}:
        raise ValueError
    objects = payload["objects"]
    if payload["transfer"] != "basic" or not isinstance(objects, list) or not 1 <= len(objects) <= 100:
        raise ValueError
    for item in objects:
        if not isinstance(item, dict) or not {"oid", "size"} <= item.keys():
            raise ValueError
        oid, size = item["oid"], item["size"]
        if not isinstance(oid, str) or not re.fullmatch("[0-9a-f]{64}", oid) or type(size) is not int or size < 0:
            raise ValueError
        if item.keys() == {"oid", "size", "error"}:
            if item["error"] != {"code": 404, "message": "Object unavailable."}:
                raise ValueError
            continue
        target = path.removesuffix("batch") + oid
        if item.keys() != {"oid", "size", "actions"} or item["actions"] != {"download": {"href": origin + target}}:
            raise ValueError
        item["actions"]["download"]["href"] = local + target
    return json.dumps(payload).encode()


class JobEgressGateway:
    """Loopback HTTP proxy allowing ONLY the control plane's `/_actions/*` and `/twirp/*` paths and blocking
    GitHub/external hosts."""

    def __init__(self, control_plane_url):
        self.control_plane_url = control_plane_url.rstrip("/")
        parsed = urlparse(self.control_plane_url)
        self.allowed_netloc = parsed.netloc
        self._server = None
        self._thread = None
        self._unix_server = None
        self._unix_thread = None
        self.blocked_requests = []

    @staticmethod
    def local_transfer_url(value, own_origin):
        """`value` on `own_origin` if it names a control-plane transfer route, else None."""
        parsed = urlparse(value) if isinstance(value, str) else None
        if parsed and parsed.scheme in ("http", "https") and parsed.path.startswith(TRANSFER_PREFIXES):
            return own_origin + parsed.path + (f"?{parsed.query}" if parsed.query else "")
        return None

    def local_blob_urls(self, body, own_origin):
        """Point the signed blob URLs in a Twirp JSON response at this gateway.

        The control plane signs URLs on the origin it was reached at, which is its own. A confined
        step can reach only the gateway, and a client that ignores HTTP_PROXY would otherwise
        connect to the control plane directly. The path and signature stay unchanged.
        """
        try:
            payload = json.loads(body)
        except ValueError:
            return body
        if not isinstance(payload, dict):
            return body
        changed = False
        for field in SIGNED_URL_FIELDS:
            # Only the control plane's own transfer routes are rewritten, whatever host spelling it used.
            local = self.local_transfer_url(payload.get(field), own_origin)
            if local is not None:
                payload[field] = local
                changed = True
        return json.dumps(payload).encode("utf-8") if changed else body

    def start(self, unix_socket_path=None):
        """Listen on host loopback and, when given, on `unix_socket_path` for confined steps.

        Confined steps have no network; their relay reaches the gateway only through the socket.
        Both listeners apply the same policy.
        """
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _handle(self):
                target = self.path
                if target.startswith(("http://", "https://")):
                    try:
                        u = urlsplit(target)
                    except ValueError:
                        self._blocked("Invalid gateway target.")
                        return
                    host = (u.hostname or "").lower()
                    own_netloc = getattr(gateway, "listen_netloc", "")
                    if host in BLOCKED_EXTERNAL_HOSTS or u.netloc not in (gateway.allowed_netloc, own_netloc):
                        self._blocked("External host is blocked by gateway_only egress policy.")
                        return
                    if not u.path.startswith(FORWARDED_PREFIXES):
                        self._blocked("Only /_actions/* and /twirp/* paths are permitted.")
                        return
                    qs = f"?{u.query}" if u.query else ""
                    forward_url = (
                        gateway.control_plane_url + u.path + qs
                        if u.netloc == own_netloc
                        else target
                    )
                else:
                    if not target.startswith(FORWARDED_PREFIXES):
                        self._blocked("Only /_actions/* and /twirp/* paths are permitted.")
                        return
                    u = urlsplit(target)
                    forward_url = gateway.control_plane_url + target

                own_origin = "http://" + getattr(gateway, "listen_netloc", "")
                path = unquote(u.path)
                if lfs := LFS_ROUTE.fullmatch(path):
                    self.connection.settimeout(30)
                    limit = MAX_LFS_BATCH_BYTES if lfs[1] == "batch" else 0
                    length_text = self.headers.get("Content-Length") or "0"
                    if (
                        path != u.path or not re.fullmatch("[0-9]{1,10}", length_text)
                        or int(length_text) > limit or "Transfer-Encoding" in self.headers
                        or len(self.headers.get_all("Content-Length", [])) > 1
                    ):
                        return self._source_error()
                length = int(self.headers.get("Content-Length") or 0)
                req_body = self.rfile.read(length) if length > 0 else None
                fwd_headers = {}
                # Range lets artifact downloads resume; signed blob URLs carry their own authority.
                for h in ("Authorization", "Content-Type", "Accept", "Git-Protocol", "Content-Encoding", "Range"):
                    if h in self.headers:
                        fwd_headers[h] = self.headers[h]
                if path.startswith("/_actions/sources/") or posixpath.normpath(path).startswith("/_actions/sources/"):
                    self._source_request(u, req_body, fwd_headers)
                    return

                opener = build_opener(ProxyHandler({}), _RelayTransferRedirects())
                req = Request(forward_url, data=req_body, headers=fwd_headers, method=self.command)
                try:
                    with opener.open(req, timeout=30) as resp:
                        data = resp.read()
                        if urlparse(forward_url).path.startswith("/twirp/"):
                            data = gateway.local_blob_urls(data, own_origin)
                        self._reply(resp.status, data, resp.getheaders(), resp.headers.get("Content-Length"))
                except HTTPError as err:
                    data = err.read()
                    self._reply(err.code, data, err.headers.items(), err.headers.get("Content-Length"))
                except (URLError, OSError) as err:
                    self._local(502, {"code": "gateway_error", "message": str(err)})

            def _source_request(self, target, body, headers):
                # A direct connection uses only the configured origin and never follows
                # redirects, even when Location names a signed artifact transfer.
                origin = urlsplit(gateway.control_plane_url)
                path = origin.path + target.path + (f"?{target.query}" if target.query else "")
                if origin.scheme not in ("http", "https"):
                    return self._source_error()
                connection = HTTPSConnection if origin.scheme == "https" else HTTPConnection
                try:
                    with closing(connection(origin.netloc, timeout=30)) as client:
                        client.request(self.command, path, body, headers)
                        with client.getresponse() as response:
                            if 300 <= response.status < 400:
                                return self._source_error()
                            lfs = LFS_ROUTE.fullmatch(target.path)
                            batch = lfs and lfs[1] == "batch"
                            limit = MAX_LFS_BATCH_BYTES if batch else MAX_SOURCE_REPLY_BYTES
                            if lfs and ("Location" in response.headers or "Link" in response.headers):
                                return self._source_error()
                            data = response.read(limit + 1)
                            if len(data) > limit or response.length:
                                return self._source_error()
                            if batch:
                                if response.status == 200:
                                    data = _local_lfs_batch(
                                        data, target.path, gateway.control_plane_url, "http://" + gateway.listen_netloc
                                    )
                                elif response.status < 400:
                                    return self._source_error()
                                else:
                                    error = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
                                    if not isinstance(error, dict) or error.keys() != {"code", "detail"}:
                                        return self._source_error()
                                    data = b'{"message":"Source request refused."}'
                            self._reply(
                                response.status, data, response.getheaders(), response.headers.get("Content-Length"),
                                no_store=bool(lfs),
                            )
                except (HTTPException, OSError, ValueError, RecursionError):
                    self._source_error()

            def _source_error(self):
                self._local(502, {"code": "gateway_error", "message": "Source request failed."})

            def _reply(self, status, data, headers, upstream_length, *, no_store=False):
                """Relay a response; for HEAD, keep the upstream Content-Length and send no body."""
                self.send_response(status)
                if no_store:
                    self.send_header("Cache-Control", "no-store")
                own_origin = "http://" + getattr(gateway, "listen_netloc", "")
                for k, v in headers:
                    if k.lower() in RELAYED_HEADERS:
                        self.send_header(k, v)
                    elif k.lower() == "location" and (local := gateway.local_transfer_url(v, own_origin)):
                        # Only redirects to transfer routes reach here; they must name this gateway.
                        self.send_header(k, local)
                # A HEAD response describes the body a GET would return.
                length = upstream_length if self.command == "HEAD" else None
                self.send_header("Content-Length", length or str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def _local(self, status, payload):
                body = json.dumps(payload).encode("utf-8")
                self._reply(status, body, [("Content-Type", "application/json")], str(len(body)))

            def _blocked(self, message):
                gateway.blocked_requests.append((self.command, SOURCE_TOKEN_RE.sub("***", self.path)))
                self._local(403, {"code": "actions_egress_blocked", "message": message})

            do_GET = _handle
            do_HEAD = _handle
            do_POST = _handle
            do_PUT = _handle
            do_DELETE = _handle
            do_PATCH = _handle

            def do_CONNECT(self):
                host = self.path.split(":", 1)[0].lower()
                gateway.blocked_requests.append(("CONNECT", self.path))
                self.send_response(403)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.listen_netloc = f"{host}:{port}"
        self.port = port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        if unix_socket_path is not None:

            class UnixHandler(Handler):
                def address_string(self):
                    return "unix"

            class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
                daemon_threads = True

            self._unix_server = UnixServer(str(unix_socket_path), UnixHandler)
            os.chmod(unix_socket_path, 0o600)
            self._unix_thread = threading.Thread(target=self._unix_server.serve_forever, daemon=True)
            self._unix_thread.start()
        return f"http://{host}:{port}"

    def stop(self):
        for server_attr, thread_attr in (("_server", "_thread"), ("_unix_server", "_unix_thread")):
            server = getattr(self, server_attr)
            if server is not None:
                server.shutdown()
                server.server_close()
                setattr(self, server_attr, None)
            thread = getattr(self, thread_attr)
            if thread is not None:
                thread.join(timeout=3)
                setattr(self, thread_attr, None)
