"""Stdlib-only M4 action runtime: bundle verification, local re-hashing, JS/composite lifecycle,
workflow commands (annotations, matchers, groups, masks, truncation), and egress gateway.
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

MAX_ARCHIVE_FILES = 4096
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_VALUE_BYTES = 64 * 1024
MAX_COMPOSITE_DEPTH = 8
BLOCKED_EXTERNAL_HOSTS = frozenset(
    {"github.com", "api.github.com", "raw.githubusercontent.com", "uploads.github.com", "objects.githubusercontent.com"}
)
WORKFLOW_CMD_RE = re.compile(r"^\s*::([^:]+)::(.*)$")


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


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
        encoded = val.encode("utf-8")
        if len(encoded) > MAX_OUTPUT_VALUE_BYTES:
            val = encoded[:MAX_OUTPUT_VALUE_BYTES].decode("utf-8", errors="ignore") + "...[truncated]"
            truncated_keys.append(name)
        result[name] = val
    return result, truncated_keys


class WorkflowCommandProcessor:
    """Process stdout workflow commands (masks, annotations, matchers, groups, stop-commands, state)."""

    def __init__(self, masks=None, workspace_root=None):
        self.masks = set(masks or ())
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.stop_token = None
        self.annotations = []
        self.groups = []
        self.matchers = {}  # owner -> list[{regexp, file, line, column, severity, message}]
        self.states = {}
        self.outputs = {}
        self.envs = {}
        self.paths = []

    def mask_text(self, text):
        out = text
        for secret in sorted(self.masks, key=len, reverse=True):
            if secret:
                out = out.replace(secret, "***")
        return out

    def _load_matcher_file(self, rel_or_abs):
        if not self.workspace_root:
            return
        p = Path(rel_or_abs)
        if not p.is_absolute():
            p = (self.workspace_root / p).resolve()
        else:
            p = p.resolve()
        if not p.is_relative_to(self.workspace_root) or not p.is_file():
            return
        try:
            doc = json.loads(p.read_text(encoding="utf-8")[:65536])
        except (OSError, ValueError):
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
                    compiled.append(
                        {
                            "re": re.compile(rx),
                            "file": pat.get("file"),
                            "line": pat.get("line"),
                            "column": pat.get("column"),
                            "severity": pat.get("severity"),
                            "message": pat.get("message"),
                        }
                    )
                except re.error:
                    continue
            if compiled:
                self.matchers[owner] = compiled

    def _apply_matchers(self, line):
        for owner, patterns in self.matchers.items():
            for pat in patterns:
                m = pat["re"].search(line)
                if not m:
                    continue

                def _grp(idx):
                    if isinstance(idx, int) and 1 <= idx <= (m.lastindex or 0):
                        return m.group(idx) or ""
                    return ""

                severity = (_grp(pat["severity"]) or "error").lower()
                if severity not in ("error", "warning", "notice"):
                    severity = "error"
                self.annotations.append(
                    {
                        "level": severity,
                        "message": self.mask_text(_grp(pat["message"]) or line),
                        "file": _grp(pat["file"]),
                        "line": _grp(pat["line"]),
                        "col": _grp(pat["column"]),
                        "matcher": owner,
                    }
                )

    def process_output(self, raw_output):
        rendered = []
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
                        if value:
                            self.masks.add(value)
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
                                "file": props.get("file", ""),
                                "line": props.get("line", ""),
                                "col": props.get("col", ""),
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
                        self.matchers.pop(owner, None)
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
                self._apply_matchers(masked_line)
            rendered.append(masked_line)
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
                            cur_step[fk] = _unquote(fv_raw)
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
                            cur_step[fk] = _unquote(fv_raw)
    return data


def load_action_metadata(action_dir):
    d = Path(action_dir)
    for fname in ("action.yml", "action.yaml"):
        p = d / fname
        if p.is_file():
            return parse_action_yaml_simple(p.read_text(encoding="utf-8"))
    raise ValueError(f"actions_missing_metadata: {action_dir}")


class JobEgressGateway:
    """Loopback HTTP proxy allowing ONLY the control plane's `/_actions/*` origin and blocking GitHub/external hosts."""

    def __init__(self, control_plane_url):
        self.control_plane_url = control_plane_url.rstrip("/")
        parsed = urlparse(self.control_plane_url)
        self.allowed_netloc = parsed.netloc
        self._server = None
        self._thread = None
        self.blocked_requests = []

    def start(self):
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _handle(self):
                target = self.path
                if target.startswith(("http://", "https://")):
                    u = urlparse(target)
                    host = (u.hostname or "").lower()
                    own_netloc = getattr(gateway, "listen_netloc", "")
                    if host in BLOCKED_EXTERNAL_HOSTS or u.netloc not in (gateway.allowed_netloc, own_netloc):
                        gateway.blocked_requests.append((self.command, target))
                        body = json.dumps(
                            {
                                "code": "actions_egress_blocked",
                                "message": f"External host {host!r} is blocked by gateway_only egress policy.",
                            }
                        ).encode("utf-8")
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if not u.path.startswith("/_actions/"):
                        gateway.blocked_requests.append((self.command, target))
                        body = json.dumps(
                            {"code": "actions_egress_blocked", "message": "Only /_actions/* paths are permitted."}
                        ).encode("utf-8")
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    qs = f"?{u.query}" if u.query else ""
                    forward_url = (
                        gateway.control_plane_url + u.path + qs
                        if u.netloc == own_netloc
                        else target
                    )
                else:
                    if not target.startswith("/_actions/"):
                        gateway.blocked_requests.append((self.command, target))
                        body = json.dumps(
                            {"code": "actions_egress_blocked", "message": "Only /_actions/* paths are permitted."}
                        ).encode("utf-8")
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    forward_url = gateway.control_plane_url + target

                length = int(self.headers.get("Content-Length") or 0)
                req_body = self.rfile.read(length) if length > 0 else None
                fwd_headers = {}
                for h in ("Authorization", "Content-Type", "Accept", "Git-Protocol", "Content-Encoding"):
                    if h in self.headers:
                        fwd_headers[h] = self.headers[h]
                opener = build_opener(ProxyHandler({}))
                req = Request(forward_url, data=req_body, headers=fwd_headers, method=self.command)
                try:
                    with opener.open(req, timeout=30) as resp:
                        data = resp.read()
                        self.send_response(resp.status)
                        for k, v in resp.getheaders():
                            if k.lower() in ("content-type", "link", "x-ratelimit-limit", "x-ratelimit-remaining", "x-bundle-sha256"):
                                self.send_header(k, v)
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                except HTTPError as err:
                    data = err.read()
                    self.send_response(err.code)
                    self.send_header("Content-Type", err.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (URLError, OSError) as err:
                    body = json.dumps({"code": "gateway_error", "message": str(err)}).encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            do_GET = _handle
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
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://{host}:{port}"

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


def run_node_script(
    node_bin,
    script_path,
    *,
    cwd,
    env,
    timeout_seconds,
):
    """Execute a Node.js action entrypoint (pre/main/post) capturing merged stdout/stderr and command files."""
    with tempfile.TemporaryDirectory(prefix="gp-act-cmd-") as cmd_dir:
        cmd_paths = {}
        for key in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY"):
            p = Path(cmd_dir) / key.lower()
            p.write_text("", encoding="utf-8")
            cmd_paths[key] = str(p)
        run_env = dict(env)
        run_env.update(cmd_paths)
        try:
            proc = subprocess.run(
                [node_bin, str(script_path)],
                cwd=str(cwd),
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=max(1.0, float(timeout_seconds)),
            )
            exit_code = proc.returncode
            sig = -exit_code if exit_code < 0 else None
            raw_out = proc.stdout.decode("utf-8", errors="replace")
            was_cancelled = False
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            sig = 9
            raw_out = (exc.stdout or b"").decode("utf-8", errors="replace") + "\n[action step timed out]\n"
            was_cancelled = True

        cmd_files = {}
        for key, p in cmd_paths.items():
            try:
                cmd_files[key] = Path(p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                cmd_files[key] = ""
        return exit_code, sig, raw_out, cmd_files, was_cancelled
