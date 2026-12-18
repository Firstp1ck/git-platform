"""Supervisor side of the launch protocol.

LaunchServer accepts launch requests from gp-wlaunch on a Unix socket that
only the Worker domain can reach, decides each one with wiproto.decide, runs
accepted launches through an Executor and returns the outcome the executor
observed. The Worker's own view of success is never consulted.

One launch runs at a time. Each connection is served by its own thread so a
client reconnecting after a lost response, a replayed frame or a conflicting
frame is answered while another launch is still active. Every wait has a
deadline: a launch whose client stays detached for detach_grace seconds is
cancelled, and accept and read calls time out so stop() always returns.

The Executor is the only part that differs between the offline tests and
the guest. The tests use a scripted executor that runs nothing, or the real
wexec.ConfinedExecutor on unprivileged processes. In the guest the
supervisor passes wexec.ConfinedExecutor, which runs each plan through
gp-wenter. Only the Worker UID may connect (SO_PEERCRED), and once the
executor halts after a cleanup or effects failure every new launch is
refused.
"""

import base64
import os
import socket
import stat
import struct
import threading
import time

import wiproto
from wiproto import Refused

ACCEPT_TICK = 0.2
READ_TIMEOUT = 0.5


class Executor:
    """Interface. start() returns a handle with cancel(signame) and wait(deadline)."""

    def start(self, plan, sink):  # pragma: no cover - interface
        raise NotImplementedError


class LaunchServer:
    def __init__(self, path, layout, pinned_entries, executor, emit, step_seconds=300, detach_grace=10.0,
                 open_fn=os.open, owner_uid=None, peer_uids=None, chown_fn=None):
        """owner_uid: the socket file's owner (the Worker UID in the guest; None keeps the creator, as an
        unprivileged test must). peer_uids: the only UIDs SO_PEERCRED may report; None means this
        process's own UID. chown_fn: the ownership seam (os.chown in the guest)."""
        self.path = path
        self.owner_uid = owner_uid
        self.peer_uids = frozenset(peer_uids) if peer_uids is not None else frozenset({os.getuid()})
        self.chown_fn = chown_fn or os.chown
        self.layout = layout
        self.pinned = pinned_entries
        self.executor = executor
        self.emit = emit
        self.step_seconds = step_seconds
        self.detach_grace = detach_grace
        self.open_fn = open_fn
        self.table = wiproto.LaunchTable()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.threads = []
        self.sock = None
        self.faults = {}
        self.action_roots = set()
        self.started_at = {}
        self.exec_at = {}
        # time.monotonic() of the job deadline; set by the supervisor when the job phase begins.
        self.job_deadline = None
        # env_overlay(plan) -> {name: value}; values never reach a record, only the names.
        self.env_overlay = lambda plan: {}

    # ---- lifecycle ----------------------------------------------------
    def start(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        self.sock.bind(self.path)
        os.chmod(self.path, 0o600)
        if self.owner_uid is not None:
            self.chown_fn(self.path, self.owner_uid, self.owner_uid)
        self.sock.listen(8)
        self.sock.settimeout(ACCEPT_TICK)
        thread = threading.Thread(target=self.accept_loop, name="wlaunch-accept", daemon=True)
        thread.start()
        self.threads.append(thread)

    def socket_facts(self):
        """Mode and owner of the socket file as this process sees them, and the UIDs allowed to connect."""
        info = os.lstat(self.path)
        return {"mode": f"{stat.S_IMODE(info.st_mode):04o}", "is_socket": stat.S_ISSOCK(info.st_mode),
                "owner_uid": info.st_uid, "expected_owner": self.owner_uid, "peer_uids": sorted(self.peer_uids)}

    def launch_started_at(self, index):
        """Time launch index's exec was proved, or None before that (W10's cancel timer).

        Accepting the request is not enough: a launch that fails before its workload runs never starts
        the timer.
        """
        with self.lock:
            return self.exec_at.get(index)

    def note_exec(self, index, when):
        """The supervisor's clock reading at the executor's proved-exec record for launch index."""
        with self.lock:
            self.exec_at.setdefault(index, when)

    def stop_accepting(self):
        """Refuse new connections and launches; active launches keep running until killed."""
        self.stopping.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass

    def stop(self, timeout=5.0):
        """Stop accepting, then wait for connection threads within timeout. Returns joined-all."""
        self.stopping.set()
        deadline = time.monotonic() + timeout
        for thread in list(self.threads):
            thread.join(max(0.0, deadline - time.monotonic()))
        if self.sock is not None:
            self.sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        return not any(t.is_alive() for t in self.threads)

    def accept_loop(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            thread = threading.Thread(target=self.serve, args=(conn,), name="wlaunch-conn", daemon=True)
            thread.start()
            self.threads.append(thread)

    # ---- one connection -----------------------------------------------
    def serve(self, conn):
        conn.settimeout(READ_TIMEOUT)
        link = Link(conn)
        try:
            pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                              struct.calcsize("3i")))
            if uid not in self.peer_uids:
                self.emit("launch_protocol_error", reason="peer_refused", detail=f"uid {uid}")
                link.send({"type": "refused", "reason": "peer_refused"})
                return
            frame = link.read_frame(self.stopping, deadline=time.monotonic() + 10)
            if frame is None:
                return
            self.handle(link, frame)
        except Refused as refusal:
            self.emit("launch_protocol_error", reason=refusal.reason, detail=refusal.detail[:200])
            link.send({"type": "refused", "reason": refusal.reason})
        finally:
            link.close()

    def handle(self, link, request):
        wiproto.check_shape(request)
        rid = request["request_id"]
        digest = wiproto.request_digest(request)
        with self.lock:
            try:
                known = self.table.known(rid, digest)
            except Refused as refusal:
                self.emit("launch_conflict", request_id=rid, digest=digest,
                          stored_digest=self.table.entries[rid]["digest"])
                link.send({"type": "refused", "reason": refusal.reason})
                return
            if known is not None:
                kind, entry = known
                if kind == "replay":
                    self.emit("launch_replay", request_id=rid, index=entry["index"], replays=entry["replays"],
                              digest=digest)
                    link.send(self.result_frame(entry))
                    return
                entry["link"] = link
                entry["detached_at"] = None
                self.emit("launch_attach", request_id=rid, index=entry["index"])
                attached = entry
            else:
                attached = None
                if self.table.active is not None:
                    self.emit("launch_busy", request_id=rid, active=self.table.active)
                    link.send({"type": "refused", "reason": "launch_busy"})
                    return
                if self.stopping.is_set() or (self.job_deadline is not None and
                                              time.monotonic() >= self.job_deadline):
                    self.table.record_refusal(rid, digest, "job_deadline")
                    self.emit("launch_refused", request_id=rid, digest=digest, mode=request["mode"],
                              reason="job_deadline", detail="")
                    link.send({"type": "refused", "reason": "job_deadline"})
                    return
                halted = getattr(self.executor, "halted", None)
                if halted:
                    # A launch whose cleanup or effects failed leaves the job in an unknown state.
                    self.table.record_refusal(rid, digest, "executor_halted")
                    self.emit("launch_refused", request_id=rid, digest=digest, mode=request["mode"],
                              reason="executor_halted", detail=str(halted)[:300])
                    link.send({"type": "refused", "reason": "executor_halted"})
                    return
                try:
                    plan = wiproto.decide(request, self.layout, self.pinned, self.open_fn)
                except Refused as refusal:
                    self.table.record_refusal(rid, digest, refusal.reason)
                    self.emit("launch_refused", request_id=rid, digest=digest, mode=request["mode"],
                              reason=refusal.reason, detail=refusal.detail[:300])
                    link.send({"type": "refused", "reason": refusal.reason})
                    return
                _, entry = self.table.admit(rid, digest)
                entry["link"] = link
                entry["detached_at"] = None
        if attached is not None:
            self.follow(attached, link)
            return
        self.run(entry, plan, link)

    def run(self, entry, plan, link):
        rid = entry["request_id"]
        public = {k: v for k, v in plan.items() if k not in wiproto.PRIVATE_PLAN_FIELDS}
        public["launch_kind"] = plan["kind"]
        if plan["kind"] == "node":
            # Frozen subset rule: an action's first launch is its main stage, a later one its post stage.
            root = wiproto.action_root(plan["entry_path"], self.layout)
            public["stage"] = "post" if root in self.action_roots else "main"
            self.action_roots.add(root)
        overlay = self.env_overlay(plan)
        if overlay:
            plan = dict(plan, env={**plan["env"], **overlay})
            public["fixture_env"] = sorted(overlay)
        self.emit("launch_start", index=entry["index"], command_files=sorted(plan["command_files"]), **public)
        started = time.monotonic()
        self.started_at[entry["index"]] = started
        result = None
        handle = None
        try:
            plan = dict(plan, index=entry["index"])
            handle = self.executor.start(plan, lambda data, fd=1: self.relay(entry, data, fd))
            deadline = started + self.step_seconds
            if self.job_deadline is not None:
                deadline = min(deadline, self.job_deadline)
            reader = threading.Thread(target=self.read_control, args=(entry, link, handle), daemon=True)
            reader.start()
            self.threads.append(reader)  # stop() joins it within its bound and reports it if still alive
            result = handle.wait(deadline, lambda: self.detached_too_long(entry, handle))
        except Exception as error:  # the executor failed: the outcome is unknown, never success
            result = {"outcome": "unknown", "error": f"{type(error).__name__}: {error}"[:300]}
        finally:
            if result is None:
                result = {"outcome": "unknown"}
        result["seconds"] = round(time.monotonic() - started, 3)
        with self.lock:
            self.table.complete(rid, result)
        self.emit("launch_end", index=entry["index"], request_id=rid, **result)
        fault = self.faults.pop("drop_result", None)
        if fault == entry["index"]:
            self.emit("fault_injected", fault="drop_result", index=entry["index"])
            return
        current = entry.get("link")
        if current is not None:
            current.send(self.result_frame(entry))

    def follow(self, entry, link):
        """A reconnected client waits for the active launch and gets its result."""
        while not self.stopping.is_set():
            with self.lock:
                if entry["state"] == "done":
                    break
            frame = link.read_frame(self.stopping, deadline=time.monotonic() + READ_TIMEOUT)
            if frame == "eof":
                with self.lock:
                    if entry.get("link") is link:
                        entry["link"], entry["detached_at"] = None, time.monotonic()
                return
            if isinstance(frame, dict) and frame.get("type") == "cancel":
                self.cancel(entry, entry.get("handle"), frame)
        if entry["state"] == "done" and entry.get("link") is link:
            # run() may already have sent it to this link; a duplicate result frame is harmless.
            link.send(self.result_frame(entry))

    def read_control(self, entry, link, handle):
        entry["handle"] = handle
        while not self.stopping.is_set() and entry["state"] != "done":
            try:
                frame = link.read_frame(self.stopping, deadline=time.monotonic() + READ_TIMEOUT)
            except Refused as refusal:
                self.emit("launch_protocol_error", request_id=entry["request_id"], reason=refusal.reason)
                frame = "eof"
            if frame == "eof":
                with self.lock:
                    if entry.get("link") is link:
                        entry["link"], entry["detached_at"] = None, time.monotonic()
                return
            if isinstance(frame, dict) and frame.get("type") == "cancel":
                self.cancel(entry, handle, frame)

    def cancel(self, entry, handle, frame):
        sig = frame.get("signal")
        if sig not in ("SIGINT", "SIGTERM"):
            self.emit("launch_protocol_error", request_id=entry["request_id"], reason="cancel_signal_invalid")
            return
        self.emit("launch_cancel", index=entry["index"], request_id=entry["request_id"], signal=sig, source="client")
        if handle is not None:
            handle.cancel(sig)

    def detached_too_long(self, entry, handle):
        """Polled by the executor's wait; cancels a launch whose client is gone."""
        with self.lock:
            since = entry.get("detached_at")
        if since is not None and time.monotonic() - since >= self.detach_grace and not entry.get("lost"):
            entry["lost"] = True
            self.emit("launch_cancel", index=entry["index"], request_id=entry["request_id"], signal="SIGTERM",
                      source="client_lost")
            handle.cancel("SIGTERM", "client_lost")
        return entry.get("lost", False)

    def relay(self, entry, data, fd=1):
        current = entry.get("link")
        if current is not None:
            for offset in range(0, len(data), 32768):
                current.send({"type": "stream", "fd": 2 if fd == 2 else 1,
                              "data": base64.b64encode(data[offset:offset + 32768]).decode()})

    @staticmethod
    def result_frame(entry):
        result = entry["result"]
        if result.get("outcome") == "refused":
            return {"type": "refused", "reason": result["reason"]}
        return {"type": "result", "request_id": entry["request_id"], "index": entry["index"],
                "exit_status": wiproto.exit_status(result), "outcome": result.get("outcome")}


class Link:
    """One client connection: framed reads with deadlines and serialised sends."""

    def __init__(self, conn):
        self.conn = conn
        self.reader = wiproto.FrameReader()
        self.pending = []
        self.send_lock = threading.Lock()
        self.closed = False

    def read_frame(self, stopping, deadline):
        """Next frame, "eof" on close, or None on deadline or stop."""
        while not self.pending:
            if stopping.is_set():
                return None
            if time.monotonic() >= deadline:
                return None
            try:
                data = self.conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return "eof"
            if not data:
                return "eof"
            self.pending.extend(self.reader.feed(data))
        return self.pending.pop(0)

    def send(self, frame):
        with self.send_lock:
            if self.closed:
                return False
            try:
                self.conn.sendall(wiproto.encode_frame(frame))
                return True
            except OSError:
                return False

    def close(self):
        with self.send_lock:
            self.closed = True
        try:
            self.conn.close()
        except OSError:
            pass
