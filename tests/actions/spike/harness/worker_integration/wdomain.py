"""Guest-side plumbing of the isolated Worker domain, the job network and the gateway.

Everything here runs in the guest supervisor (wsupervisor.py) as outer UID 0,
except the pure helpers, which the offline tests call directly.

Topology (three network namespaces, created by the supervisor):

  outer     the double (guest/double.mjs, read-only) on 127.0.0.1:DOUBLE_PORT
            and the supervisor itself. Neither the Worker nor a step can
            reach it: the gateway is the only path.
  worker    Runner.Worker. The gateway's Worker listener (127.0.0.1:8081)
            is the only open port; actions.localhost resolves to 127.0.0.1
            through a bind-mounted /etc/hosts.
  job       every workflow step. The gateway's workload listener
            (127.0.0.1:8080) is the only open port, same hosts file.

The gateway's listening sockets are created inside the worker and job
namespaces by a short-lived thread that calls setns(CLONE_NEWNET) on itself
(network namespaces are per thread), so one gateway process serves all
three namespaces without a forwarding hop. Forwarding to the double uses a
socket created in the outer namespace.

The Worker is started by the supervisor itself, through gp-wenter worker
mode, as Runner.Worker spawnclient IN OUT with two pipe descriptors. The
job message and the optional cancel go in as the runner's own ProcessChannel
frames: int32 LE message type, int32 LE body length in bytes, UTF-16LE body
(Runner.Common/ProcessChannel.cs, StreamString). No driver process runs in
the Worker domain. The Worker's exit status comes from the supervisor's own
waitpid, never from Worker output.
"""

import hashlib
import http.client
import http.server
import json
import os
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
import zipfile

MESSAGE_JOB, MESSAGE_CANCEL = 1, 2
WORKER_PORT, WORKLOAD_PORT = 8081, 8080
WORKER_IN_FD, WORKER_OUT_FD = 7, 8
NETNS_FD = 9
HOSTS_TEXT = "127.0.0.1 localhost actions.localhost\n::1 localhost\n"
REQUEST_BODY_MAX = 64 * 1024 * 1024
UPSTREAM_SECONDS = 60
WORKSPACE_FILES_MAX = 4096
WORKSPACE_FILE_BYTES = 64 * 1024 * 1024
ZIP_MEMBERS_MAX = 256
CLONE_NEWNET = 0x40000000
# Paths stay outside every tree gp-wenter rebinds (see gp-wenter.c step mode).
RUNNER_ROOT = "/gpw/runner"
SHIM_DIR = "/run/gp-wshim"


# ---- spawnclient framing -------------------------------------------------
def frame(message_type, body):
    """One ProcessChannel message as the stock Runner.Listener writes it."""
    data = body.encode("utf-16-le")
    return struct.pack("<ii", message_type, len(data)) + data


def parse_frames(data):
    """Inverse of frame(), for the tests. Returns [(type, body)]; raises ValueError on a partial frame."""
    out, offset = [], 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError("partial header")
        kind, length = struct.unpack_from("<ii", data, offset)
        offset += 8
        if length < 0 or offset + length > len(data):
            raise ValueError("partial body")
        out.append((kind, data[offset:offset + length].decode("utf-16-le")))
        offset += length
    return out


# ---- files the Worker reads ------------------------------------------------
def runner_file(server_url, work_folder="_work"):
    """The .runner settings file. Same fields as the M0 runner scenario (scenarios/runner/run.sh)."""
    return {"agentId": 1, "agentName": "gp-worker-integration", "poolId": 1, "poolName": "Default",
            "serverUrl": server_url, "gitHubUrl": server_url, "workFolder": work_folder,
            "disableUpdate": True, "ephemeral": True}


def shim_config(sock, state_dir):
    return {"socket": sock, "state_dir": state_dir}


def worker_allowlist(runner_root, shim_dir, interpreters):
    """Exec allowlist of the Worker domain: the runner's own binaries, the two shims and their interpreters.

    interpreters: the ELF loader of Runner.Worker and the interpreter of the
    shims' shebang (python3). The shim interpreter is a known gap: the Worker
    domain can exec python3 (see decision.md); it still cannot exec bash, node
    or anything in the workspace (noexec), and every workflow process goes
    through the launch server.
    """
    paths = [runner_root + "/bin", runner_root + "/externals/node24/bin", shim_dir]
    return sorted(set(paths) | {p for p in interpreters if p})


def worker_enter_argv(wenter, cgroup, netns_fd, shim_dir, runner_root, hosts, wsrc, workspace, uid, gid, allow):
    argv = [wenter, "--traceme", "worker", cgroup, str(netns_fd), shim_dir, runner_root, hosts, wsrc, workspace,
            str(uid), str(gid)]
    for path in allow:
        argv += ["--allow", path]
    return argv + ["--", runner_root + "/bin/Runner.Worker", "spawnclient", str(WORKER_IN_FD), str(WORKER_OUT_FD)]


def step_enter_argv(wenter, cgroup, netns_fd, job, runner_root, work, temp, workspace, plan):
    return [wenter, "--traceme", "step", cgroup, str(netns_fd), job, runner_root, work, temp, workspace,
            plan["cwd"], "--", *plan["workload_argv"]]


# ---- namespaces and sockets ---------------------------------------------------
def listen_in(netns_path, port, setns=None):
    """A listening TCP socket on 127.0.0.1:port inside the network namespace at netns_path.

    The calling thread is never moved: a helper thread enters the namespace,
    creates the socket and ends. The socket keeps its namespace.
    """
    setns = setns or os.setns
    result = {}

    def worker():
        try:
            fd = os.open(netns_path, os.O_RDONLY | os.O_CLOEXEC)
            try:
                setns(fd, CLONE_NEWNET)
            finally:
                os.close(fd)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(64)
            result["sock"] = sock
        except Exception as error:  # reported to the caller below
            result["error"] = error

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(10)
    if "sock" not in result:
        raise RuntimeError(f"listener {port} in {netns_path}: {result.get('error', 'timeout')}")
    return result["sock"]


# ---- gateway HTTP ------------------------------------------------------------
class Upstream:
    """Forwarding to the double over a fresh connection per request (outer namespace)."""

    def __init__(self, host, port, timeout=UPSTREAM_SECONDS):
        self.host, self.port, self.timeout = host, port, timeout
        self.calls = 0

    def __call__(self, method, target, headers, body):
        self.calls += 1
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            keep = {k: v for k, v in headers.items() if k.lower() not in ("host", "connection", "content-length",
                                                                             "transfer-encoding")}
            conn.request(method, target, body=body or None, headers=keep)
            response = conn.getresponse()
            data = response.read(REQUEST_BODY_MAX + 1)
            if len(data) > REQUEST_BODY_MAX:
                return 502, {}, b""
            return response.status, dict(response.getheaders()), data
        finally:
            conn.close()


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A peer that hangs up (the Worker or a step being killed) is routine and must not reach stderr,
        # which would mix into the supervisor's console; anything else still reports.
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def __init__(self, sock, handler):
        # The socket already listens in its namespace; skip bind/activate.
        socketserver.BaseServer.__init__(self, sock.getsockname(), handler)
        self.socket = sock
        self.server_name, self.server_port = "127.0.0.1", sock.getsockname()[1]


def serve(gateway, listener, sock):
    """Serve one gateway listener ("worker" or "workload") on an already listening socket. Returns the server."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            # Requests carry bearer tokens in headers and signatures in queries; the gateway records them redacted.
            pass

        def handle_one(self):
            length = self.headers.get("content-length")
            size = int(length) if length and length.isdigit() else 0
            if self.headers.get("transfer-encoding") or size > REQUEST_BODY_MAX:
                # The body stays unread, so the connection cannot carry another request.
                self.close_connection = True
                return self.reply(411 if self.headers.get("transfer-encoding") else 413, {}, b"")
            body = self.rfile.read(size) if size else b""
            status, headers, data = gateway.handle(listener, self.command, self.path, dict(self.headers), body)
            self.reply(status, headers, data)

        def reply(self, status, headers, data):
            self.send_response(status)
            for key, value in headers.items():
                if key.lower() not in ("content-length", "connection", "transfer-encoding", "date", "server"):
                    self.send_header(key, value)
            if self.close_connection:
                self.send_header("connection", "close")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_HEAD = do_DELETE = do_PATCH = handle_one

    server = _Server(sock, Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
    return server


# ---- the Worker process --------------------------------------------------------
class WorkerProcess:
    """Runner.Worker under gp-wenter worker mode, spawned by the supervisor.

    spawn() hands gp-wenter the read end of the job pipe as WORKER_IN_FD and
    the write end of the reply pipe as WORKER_OUT_FD. The supervisor writes
    the job frame (and the cancel frame, for W10) itself. wait() is the
    supervisor's own waitpid with a deadline.
    """

    def __init__(self, argv, env, pass_fds=None, spawn=os.posix_spawn):
        self.argv, self.env, self.spawn = argv, env, spawn
        self.pass_fds = dict(pass_fds or {})
        self.pid = None
        self.to_worker = None
        self.from_worker = None
        self.sent = []

    def start(self, out_fd, err_fd):
        job_r, job_w = os.pipe2(os.O_CLOEXEC)
        rep_r, rep_w = os.pipe2(os.O_CLOEXEC)
        null = os.open("/dev/null", os.O_RDONLY | os.O_CLOEXEC)
        try:
            self.pid = self.spawn(self.argv[0], self.argv, self.env, file_actions=[
                (os.POSIX_SPAWN_DUP2, null, 0), (os.POSIX_SPAWN_DUP2, out_fd, 1), (os.POSIX_SPAWN_DUP2, err_fd, 2),
                (os.POSIX_SPAWN_DUP2, job_r, WORKER_IN_FD), (os.POSIX_SPAWN_DUP2, rep_w, WORKER_OUT_FD),
                *((os.POSIX_SPAWN_DUP2, src, dst) for dst, src in sorted(self.pass_fds.items()))],
                setsigmask=(), setsigdef=(13, 25, 2, 15))
        finally:
            for fd in (job_r, rep_w, null):
                os.close(fd)
        self.to_worker, self.from_worker = job_w, rep_r
        return self.pid

    def send(self, message_type, body):
        data = frame(message_type, body)
        view = memoryview(data)
        while view:
            view = view[os.write(self.to_worker, view):]
        self.sent.append({"type": message_type, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})

    def close_input(self):
        if self.to_worker is not None:
            os.close(self.to_worker)
            self.to_worker = None


# ---- observations after the job ------------------------------------------------
def workspace_manifest(root, limit=WORKSPACE_FILES_MAX):
    """{relative path: {size, sha256}} of regular files, without following links; complete False when truncated.

    Links and special files are listed with their type only, so a planted
    link is visible without being followed.
    """
    files, complete = {}, True
    for top, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for name in sorted(names):
            if len(files) >= limit:
                return files, False
            path = os.path.join(top, name)
            rel = os.path.relpath(path, root)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                files[rel] = {"type": "link" if stat.S_ISLNK(info.st_mode) else "special"}
                continue
            if info.st_size > WORKSPACE_FILE_BYTES:
                files[rel] = {"size": info.st_size, "sha256": None}
                complete = False
                continue
            digest = hashlib.sha256()
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            files[rel] = {"size": info.st_size, "sha256": digest.hexdigest()}
    return files, complete


def service_summary(state_dir):
    """The double's state as the frozen expectations describe it: artifacts with zip members, caches by key.

    Cache members are not listed: the cache archives are zstd tars and the
    guest Python has no zstd reader; no frozen expectation names cache members.
    """
    with open(os.path.join(state_dir, "state.json"), "rb") as handle:
        state = json.loads(handle.read(4 * 1024 * 1024))
    artifacts = []
    for item in state.get("artifacts", []):
        entry = {"name": item.get("name"), "finalized": item.get("finalized") is True}
        blob = os.path.join(state_dir, "blobs", f"artifact-{item.get('id')}")
        if entry["finalized"] and os.path.isfile(blob) and not os.path.islink(blob):
            members = {}
            with zipfile.ZipFile(blob) as archive:
                for info in archive.infolist()[:ZIP_MEMBERS_MAX]:
                    if info.is_dir() or info.file_size > WORKSPACE_FILE_BYTES:
                        continue
                    data = archive.read(info)
                    members[info.filename] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            entry["zip_members"] = members
        artifacts.append(entry)
    caches = [{"key": c.get("key"), "finalized": c.get("finalized") is True} for c in state.get("caches", [])]
    return {"artifacts": artifacts, "caches": caches}


def wait_for_port(host, port, deadline):
    while time.monotonic() < deadline:
        try:
            socket.create_connection((host, port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False
