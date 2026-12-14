"""Launch protocol between the Worker-domain launch client and the supervisor.

The unmodified Runner.Worker starts every supported step process by
executing a file that, in the Worker's mount namespace, resolves to the
launch client gp-wlaunch: the PATH shim named bash for ScriptHandler, and
externals/node24/bin/node for NodeScriptActionHandler. The client turns that
exec into one launch request; the supervisor decides, runs the step in the
confined workload and returns the observed outcome.

This module holds the parts both sides share and the supervisor's decision
logic. Nothing in it trusts the Worker: every request is checked against the
fixed launch templates (runner 2.339.0 source, see frozen/cases.json), the
paths are mapped only inside the fixed layout, and script and entry digests
are computed by the supervisor from the files themselves.

Wire format: each frame is a 4-byte big-endian length followed by that many
bytes of canonical JSON. A frame over MAX_FRAME bytes is a protocol error.

Standard library only: the supervisor runs on the stock guest Python.
"""

import hashlib
import json
import os
import re
import stat
import struct

MAX_FRAME = 65536
MAX_ARGV = 16
MAX_ENV = 512
MAX_ENV_BYTES = 49152
MAX_SCRIPT = 1024 * 1024
MAX_ENTRY = 16 * 1024 * 1024
COMMAND_FILE_KEYS = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# Handler.cs:185 names inputs INPUT_{key.Replace(' ', '_').ToUpperInvariant()}: hyphens stay, as in the
# pinned actions' fetch-depth, if-no-files-found or restore-keys. Only INPUT_ names may carry them.
INPUT_NAME = re.compile(r"INPUT_[A-Z0-9_][A-Z0-9_-]{0,121}")
SCRIPT_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.sh")

# ScriptHandler argument formats (ScriptHandlerHelpers, runner 2.339.0):
# no shell key resolves bash with "-e {0}"; shell: bash uses the full form.
SHELL_TEMPLATES = {
    "bash-default": ["-e"],
    "bash": ["--noprofile", "--norc", "-e", "-o", "pipefail"],
}


class Refused(Exception):
    """A request the supervisor will not run. reason is a stable label."""

    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def encode_frame(obj):
    data = canonical(obj).encode("ascii")
    if len(data) > MAX_FRAME:
        raise Refused("frame_too_large", str(len(data)))
    return struct.pack(">I", len(data)) + data


class FrameReader:
    """Incremental frame decoder; feed() returns complete frames."""

    def __init__(self):
        self.buffer = b""

    def feed(self, data):
        self.buffer += data
        frames = []
        while len(self.buffer) >= 4:
            (size,) = struct.unpack(">I", self.buffer[:4])
            if size > MAX_FRAME:
                raise Refused("frame_too_large", str(size))
            if len(self.buffer) < 4 + size:
                break
            body, self.buffer = self.buffer[4:4 + size], self.buffer[4 + size:]
            try:
                frame = json.loads(body.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                raise Refused("frame_malformed") from None
            if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
                raise Refused("frame_malformed")
            frames.append(frame)
        return frames


def request_digest(request):
    """Digest of everything that determines what a launch would run."""
    fields = {k: request[k] for k in ("mode", "argv", "cwd", "env")}
    return hashlib.sha256(canonical(fields).encode("ascii")).hexdigest()


class Layout:
    """Fixed paths. Worker and workload see the same strings for shared paths."""

    def __init__(self, runner, work, temp, workspace, bash_shim, workload_bash="/usr/bin/bash",
                 workspace_backing=None):
        """workspace_backing: where the supervisor finds the workspace. The Worker sees JOB/workspace only
        through its own bind at the workspace path, so the supervisor reads workspace files from the
        backing directory while every plan and argv keeps the logical path. None: the same directory."""
        self.runner = runner.rstrip("/")
        self.work = work.rstrip("/")
        self.temp = temp.rstrip("/")
        self.workspace = workspace.rstrip("/")
        self.actions = self.work + "/_actions"
        self.node = self.runner + "/externals/node24/bin/node"
        self.bash_shim = bash_shim
        self.workload_bash = workload_bash
        self.command_dir = self.temp + "/_runner_file_commands"
        self.workspace_backing = (workspace_backing or self.workspace).rstrip("/")

    def read_path(self, path):
        """The path the supervisor opens for a logical path; only workspace paths are mapped."""
        if _inside(path, self.workspace):
            return self.workspace_backing + path[len(self.workspace):]
        return path

    def to_json(self):
        return {"runner": self.runner, "work": self.work, "temp": self.temp, "workspace": self.workspace,
                "bash_shim": self.bash_shim, "workload_bash": self.workload_bash}


def _inside(path, root):
    return path == root or path.startswith(root + "/")


def _clean_abs(path):
    """An absolute, normalised path without dot segments, or None."""
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
        return None
    if os.path.normpath(path) != path or "/../" in path + "/" or "/./" in path + "/":
        return None
    return path


def check_shape(request):
    """Reject anything that is not a well-formed launch request."""
    if request.get("type") != "launch":
        raise Refused("frame_unexpected", str(request.get("type"))[:40])
    if not isinstance(request.get("request_id"), str) or not REQUEST_ID.fullmatch(request["request_id"]):
        raise Refused("request_id_invalid")
    if request.get("mode") not in ("bash", "node"):
        raise Refused("mode_unsupported", str(request.get("mode"))[:40])
    argv = request.get("argv")
    if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGV or \
            not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise Refused("argv_invalid")
    if _clean_abs(request.get("cwd")) is None:
        raise Refused("cwd_invalid")
    env = request.get("env")
    if not isinstance(env, dict) or len(env) > MAX_ENV:
        raise Refused("env_invalid")
    total = 0
    for key, value in env.items():
        if not isinstance(value, str) or not (ENV_NAME.fullmatch(key) or INPUT_NAME.fullmatch(key)) or \
                "\0" in value:
            raise Refused("env_invalid", key[:40])
        total += len(key) + len(value) + 2
    if total > MAX_ENV_BYTES:
        raise Refused("env_too_large", str(total))


def classify(request, layout):
    """Match a well-formed request to one launch template.

    Returns {"kind": "shell", "template", "script_path"} or
    {"kind": "node", "entry_path"}. Anything else is refused, including
    another shell, extra arguments, a script outside the Worker's temp
    directory and a node entry outside the action and workspace trees.
    """
    argv, mode = request["argv"], request["mode"]
    if mode == "bash":
        if argv[0] != layout.bash_shim:
            raise Refused("launcher_path_mismatch", argv[0][:200])
        for name, flags in SHELL_TEMPLATES.items():
            if argv[1:-1] == flags and len(argv) == len(flags) + 2:
                script = _clean_abs(argv[-1])
                if script is None or os.path.dirname(script) != layout.temp or \
                        not SCRIPT_NAME.fullmatch(os.path.basename(script)):
                    raise Refused("script_path_invalid", argv[-1][:200])
                return {"kind": "shell", "template": name, "script_path": script}
        raise Refused("template_mismatch", " ".join(argv[1:])[:200])
    if argv[0] != layout.node:
        raise Refused("launcher_path_mismatch", argv[0][:200])
    if len(argv) != 2:
        raise Refused("template_mismatch", "node takes exactly one entry")
    entry = _clean_abs(argv[1])
    if entry is None:
        entry = local_dot_entry(argv[1], layout)
    if entry is None or not (_inside(entry, layout.actions) or _inside(entry, layout.workspace)) or \
            entry in (layout.actions, layout.workspace):
        raise Refused("entry_path_invalid", argv[1][:200])
    # entry_path is the Worker's own spelling, which the workload runs unchanged; entry_resolved is the
    # file the supervisor reads, pins and groups by.
    return {"kind": "node", "entry_path": argv[1], "entry_resolved": entry}


def local_dot_entry(path, layout):
    """The clean workspace path for the one dotted form the stock Worker produces, or None.

    The stock Worker joins the workspace, a local action's reference as written in the workflow
    (`./.github/actions/x`) and the entry file without normalising, so a local entry arrives as
    WORKSPACE/./rest (W03, trial-20261214.json sequences 13 and 19). Only that single leading `./` directly after the workspace is accepted, and rest must
    itself be clean: no further dot segments, empty components or other trees.
    """
    prefix = layout.workspace + "/./"
    if not isinstance(path, str) or not path.startswith(prefix):
        return None
    return _clean_abs(layout.workspace + "/" + path[len(prefix):])


def check_context(request, layout):
    """Working directory and command files must stay inside the fixed layout."""
    if not _inside(request["cwd"], layout.workspace):
        raise Refused("cwd_outside_workspace", request["cwd"][:200])
    files = {}
    for key in COMMAND_FILE_KEYS:
        value = request["env"].get(key)
        if value is None:
            continue
        path = _clean_abs(value)
        if path is None or os.path.dirname(path) != layout.command_dir:
            raise Refused("command_file_path_invalid", key)
        files[key] = path
    return files


def read_regular(path, limit, open_fn=os.open):
    """Read a regular file without following a final symlink, within limit.

    Every directory component is also opened with O_NOFOLLOW, so a symlinked
    directory planted in a mapped tree cannot redirect the read.
    """
    parts = [p for p in path.split("/") if p]
    flags_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = open_fn("/", flags_dir)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, flags_dir, dir_fd=fd)
            os.close(fd)
            fd = nxt
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    except OSError as error:
        os.close(fd)
        raise Refused("file_unreadable", f"{path[:200]}: {error.strerror}") from None
    os.close(fd)
    try:
        info = os.fstat(leaf)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("file_not_regular", path[:200])
        if info.st_size > limit:
            raise Refused("file_too_large", f"{path[:200]}: {info.st_size}")
        chunks, size = [], 0
        while True:
            chunk = os.read(leaf, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise Refused("file_too_large", path[:200])
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(leaf)


def decide(request, layout, pinned_entries, open_fn=os.open):
    """Full supervisor decision for one launch request.

    Returns a launch plan: the template match, the content digest the
    supervisor computed, the workload argv and the command files to stage.
    pinned_entries maps entry sha256 to a label; an unpinned node entry is
    refused before anything runs.
    """
    check_shape(request)
    match = classify(request, layout)
    files = check_context(request, layout)
    if match["kind"] == "shell":
        content = read_regular(layout.read_path(match["script_path"]), MAX_SCRIPT, open_fn)
        digest = hashlib.sha256(content).hexdigest()
        argv = [layout.workload_bash, *request["argv"][1:]]
        plan = {"kind": "shell", "template": match["template"], "script_path": match["script_path"],
                "script_sha256": digest, "script_bytes": len(content)}
    else:
        content = read_regular(layout.read_path(match["entry_resolved"]), MAX_ENTRY, open_fn)
        digest = hashlib.sha256(content).hexdigest()
        if digest not in pinned_entries:
            raise Refused("entry_not_pinned", f"{match['entry_path'][:200]} {digest}")
        argv = [layout.node, match["entry_path"]]
        plan = {"kind": "node", "entry_path": match["entry_path"], "entry_resolved": match["entry_resolved"],
                "entry_sha256": digest, "entry_label": pinned_entries[digest]}
    plan.update(request_id=request["request_id"], digest=request_digest(request), workload_argv=argv,
                worker_argv=list(request["argv"]),
                cwd=request["cwd"], command_files=files, env=dict(request["env"]))
    return plan


def action_root(entry_path, layout):
    """The directory that identifies one action: _actions/<owner>/<repo>/<ref>, or a local action's directory.

    A local entry in the Worker's dotted spelling belongs to the same action as its clean form.
    """
    entry_path = local_dot_entry(entry_path, layout) or entry_path
    if _inside(entry_path, layout.actions):
        parts = entry_path[len(layout.actions) + 1:].split("/")
        return layout.actions + "/" + "/".join(parts[:3])
    return os.path.dirname(entry_path)


# Fields that never enter a record: the environment carries runtime tokens.
PRIVATE_PLAN_FIELDS = ("command_files", "kind", "env")


def exit_status(outcome):
    """Map a supervisor outcome to the exit status the client reports.

    A signalled step reports 128 + signal, as bash does, so the Worker sees
    the same failure it would see for a directly launched process. Anything
    the supervisor could not observe is 1, never 0.
    """
    if outcome.get("outcome") == "exited" and isinstance(outcome.get("code"), int):
        return outcome["code"] & 0xFF
    if outcome.get("outcome") == "signaled" and isinstance(outcome.get("signal"), int):
        return 128 + outcome["signal"]
    return 1


class LaunchTable:
    """Idempotency and exclusivity for launch requests within one job.

    A request_id names one launch for the whole job. The same id and digest
    after completion returns the stored result without a new execution (a
    replayed request or a client reconnecting after a lost response). The
    same id with another digest is a conflict. A new id while another launch
    is active is refused as busy: the Worker runs steps one at a time, so a
    second concurrent launch is not upstream behaviour.
    """

    def __init__(self):
        self.entries = {}
        self.active = None
        self.order = []

    def admit(self, request_id, digest):
        """Return ("new" | "replay" | "attach", entry) or raise Refused."""
        entry = self.entries.get(request_id)
        if entry is not None:
            if entry["digest"] != digest:
                raise Refused("request_conflict", request_id)
            if entry["state"] == "done":
                entry["replays"] += 1
                return "replay", entry
            return "attach", entry
        if self.active is not None:
            raise Refused("launch_busy", self.active)
        entry = {"request_id": request_id, "digest": digest, "state": "active", "result": None,
                 "replays": 0, "index": len(self.order) + 1}
        self.entries[request_id] = entry
        self.order.append(request_id)
        self.active = request_id
        return "new", entry

    def complete(self, request_id, result):
        entry = self.entries[request_id]
        entry["state"] = "done"
        entry["result"] = result
        if self.active == request_id:
            self.active = None

    def known(self, request_id, digest):
        """For an id seen before: ("replay" | "attach", entry); None for a new id."""
        if request_id not in self.entries:
            return None
        return self.admit(request_id, digest)

    def record_refusal(self, request_id, digest, reason):
        """Store a refusal so a replayed request gets the same answer without a new decision."""
        self.entries[request_id] = {"request_id": request_id, "digest": digest, "state": "done",
                                    "result": {"outcome": "refused", "reason": reason}, "replays": 0,
                                    "index": None}
