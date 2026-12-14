"""Offline tests for the Worker integration harness.

Usage (repository root):
    t3-build timeout 300s python3 -IB tests/actions/spike/harness/worker_integration/test_worker_integration.py

Nothing here starts a guest, the Worker, a workflow step or an action. The
launch tests use a scripted executor that runs no process; the client tests
start gp-wlaunch itself against a Unix socket in a private temporary
directory. The Landlock test execs copies of /usr/bin/true in a forked
child. The admission compile tests run the read-only runner-job.mjs compiler
with the pinned parser and skip when that cache is absent.
"""

import atexit
import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "confined"))
import admission  # noqa: E402
import cmdfiles  # noqa: E402
import compile as wcompile  # noqa: E402
import gateway  # noqa: E402
import preflight  # noqa: E402
import records  # noqa: E402
import wiproto  # noqa: E402
import wjail  # noqa: E402
import wledger  # noqa: E402
import whost  # noqa: E402
import wseed  # noqa: E402
import wserver  # noqa: E402
import wdomain  # noqa: E402
import wexec  # noqa: E402
import wsupervisor  # noqa: E402
import wbudget  # noqa: E402
import wvalidate  # noqa: E402
from wiproto import Refused  # noqa: E402

CASES = wvalidate.load_cases()
SCRATCH_ROOT = "/mnt/SSD_NVME_4TB/Development/Build/tmp"
CLIENT_SECONDS = 20


def scratch():
    base = SCRATCH_ROOT if os.path.isdir(SCRATCH_ROOT) else None
    return tempfile.mkdtemp(prefix="gp-wi-test-", dir=base)


class Tree:
    """A fake runner/work/temp/workspace layout under a private directory."""

    def __init__(self):
        self.root = scratch()
        self.runner = self.root + "/runner"
        self.work = self.runner + "/_work"
        self.temp = self.work + "/_temp"
        self.workspace = self.work + "/repo/repo"
        self.shim = self.root + "/shim/bash"
        for path in (self.temp + "/_runner_file_commands", self.workspace, self.work + "/_actions/actions/x/v1",
                     self.runner + "/externals/node24/bin", self.root + "/shim"):
            os.makedirs(path, exist_ok=True)
        self.layout = wiproto.Layout(self.runner, self.work, self.temp, self.workspace, self.shim)

    def script(self, text, name=None):
        path = f"{self.temp}/{name or uuid.uuid4()}.sh"
        with open(path, "w") as handle:
            handle.write(text)
        return path, hashlib.sha256(text.encode()).hexdigest()

    def entry(self, rel, text):
        path = f"{self.work}/_actions/{rel}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)
        return path, hashlib.sha256(text.encode()).hexdigest()

    def request(self, argv, mode="bash", env=None, cwd=None, rid=None):
        return {"type": "launch", "request_id": rid or uuid.uuid4().hex, "mode": mode, "argv": argv,
                "cwd": cwd or self.workspace, "env": env if env is not None else {"PATH": "/usr/bin"}}

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


# ---------------------------------------------------------------------------
class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.t = Tree()

    def tearDown(self):
        self.t.cleanup()

    def test_shell_templates_match_runner_formats(self):
        path, digest = self.t.script("echo hi\n")
        plan = wiproto.decide(self.t.request([self.t.shim, "-e", path]), self.t.layout, {})
        self.assertEqual((plan["template"], plan["script_sha256"]), ("bash-default", digest))
        self.assertEqual(plan["workload_argv"], ["/usr/bin/bash", "-e", path])
        plan = wiproto.decide(self.t.request([self.t.shim, "--noprofile", "--norc", "-e", "-o", "pipefail", path]),
                              self.t.layout, {})
        self.assertEqual(plan["template"], "bash")

    def test_shell_refusals(self):
        path, _ = self.t.script("echo hi\n")
        cases = [
            ([self.t.shim, "-e", "-x", path], "template_mismatch"),
            ([self.t.shim, path], "template_mismatch"),
            (["/usr/bin/bash", "-e", path], "launcher_path_mismatch"),
            ([self.t.shim, "-e", self.t.workspace + "/" + os.path.basename(path)], "script_path_invalid"),
            ([self.t.shim, "-e", self.t.temp + "/../_temp/" + os.path.basename(path)], "script_path_invalid"),
            ([self.t.shim, "-e", self.t.temp + "/script.sh"], "script_path_invalid"),
            ([self.t.shim, "-e", f"{self.t.temp}/{uuid.uuid4()}.sh"], "file_unreadable"),
        ]
        for argv, reason in cases:
            with self.subTest(argv=argv):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(self.t.request(argv), self.t.layout, {})
                self.assertEqual(caught.exception.reason, reason)

    def test_unsupported_mode_refused(self):
        request = self.t.request(["/usr/bin/sh", "-e", "x"], mode="sh")
        with self.assertRaises(Refused) as caught:
            wiproto.decide(request, self.t.layout, {})
        self.assertEqual(caught.exception.reason, "mode_unsupported")

    def test_node_entries(self):
        entry, digest = self.t.entry("actions/x/v1/dist/index.js", "console.log(1)\n")
        plan = wiproto.decide(self.t.request([self.t.layout.node, entry], mode="node"), self.t.layout, {digest: "x"})
        self.assertEqual((plan["kind"], plan["entry_sha256"], plan["entry_label"]), ("node", digest, "x"))
        local = self.t.workspace + "/.github/actions/r/main.js"
        os.makedirs(os.path.dirname(local))
        with open(local, "w") as handle:
            handle.write("1\n")
        local_digest = hashlib.sha256(b"1\n").hexdigest()
        wiproto.decide(self.t.request([self.t.layout.node, local], mode="node"), self.t.layout, {local_digest: "l"})
        cases = [
            ([self.t.layout.node, entry], {}, "entry_not_pinned"),
            ([self.t.layout.node, "/etc/passwd"], {digest: "x"}, "entry_path_invalid"),
            ([self.t.layout.node, entry, "--extra"], {digest: "x"}, "template_mismatch"),
            ([self.t.layout.node, "-e", entry], {digest: "x"}, "template_mismatch"),
            ([self.t.layout.node, "--no-maglev", entry], {digest: "x"}, "template_mismatch"),
            (["/usr/bin/node", entry], {digest: "x"}, "launcher_path_mismatch"),
        ]
        for argv, pins, reason in cases:
            with self.subTest(argv=argv):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(self.t.request(argv, mode="node"), self.t.layout, pins)
                self.assertEqual(caught.exception.reason, reason)

    def test_links_fifos_and_size_are_refused(self):
        real, _ = self.t.script("echo real\n")
        link = f"{self.t.temp}/{uuid.uuid4()}.sh"
        os.symlink(real, link)
        fifo = f"{self.t.temp}/{uuid.uuid4()}.sh"
        os.mkfifo(fifo)
        big, _ = self.t.script("#" * (wiproto.MAX_SCRIPT + 1))
        for path, reason in ((link, "file_unreadable"), (fifo, "file_not_regular"), (big, "file_too_large")):
            with self.subTest(path=path):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(self.t.request([self.t.shim, "-e", path]), self.t.layout, {})
                self.assertEqual(caught.exception.reason, reason)
        # A symlinked directory inside the action tree cannot redirect a node entry.
        outside = self.t.root + "/outside"
        os.makedirs(outside)
        with open(outside + "/index.js", "w") as handle:
            handle.write("x\n")
        os.symlink(outside, self.t.work + "/_actions/actions/evil")
        digest = hashlib.sha256(b"x\n").hexdigest()
        with self.assertRaises(Refused) as caught:
            wiproto.decide(self.t.request([self.t.layout.node, self.t.work + "/_actions/actions/evil/index.js"],
                                          mode="node"), self.t.layout, {digest: "x"})
        self.assertEqual(caught.exception.reason, "file_unreadable")

    def test_context_checks(self):
        path, _ = self.t.script("true\n")
        with self.assertRaises(Refused) as caught:
            wiproto.decide(self.t.request([self.t.shim, "-e", path], cwd="/etc"), self.t.layout, {})
        self.assertEqual(caught.exception.reason, "cwd_outside_workspace")
        env = {"GITHUB_OUTPUT": self.t.workspace + "/out"}
        with self.assertRaises(Refused) as caught:
            wiproto.decide(self.t.request([self.t.shim, "-e", path], env=env), self.t.layout, {})
        self.assertEqual(caught.exception.reason, "command_file_path_invalid")
        good = {"GITHUB_OUTPUT": self.t.temp + "/_runner_file_commands/set_output_1"}
        plan = wiproto.decide(self.t.request([self.t.shim, "-e", path], env=good), self.t.layout, {})
        self.assertEqual(plan["command_files"], good)
        for bad in ({"A": "x\0y"}, {"1A": "x"}, {"A": "x" * (wiproto.MAX_ENV_BYTES + 1)}):
            with self.assertRaises(Refused):
                wiproto.decide(self.t.request([self.t.shim, "-e", path], env=bad), self.t.layout, {})

    def test_frames(self):
        reader = wiproto.FrameReader()
        data = wiproto.encode_frame({"type": "a"}) + wiproto.encode_frame({"type": "b"})
        self.assertEqual(reader.feed(data[:5]), [])
        self.assertEqual([f["type"] for f in reader.feed(data[5:])], ["a", "b"])
        with self.assertRaises(Refused):
            wiproto.FrameReader().feed((wiproto.MAX_FRAME + 1).to_bytes(4, "big"))
        with self.assertRaises(Refused):
            wiproto.FrameReader().feed((3).to_bytes(4, "big") + b"[1]")
        with self.assertRaises(Refused):
            wiproto.encode_frame({"type": "x", "d": "y" * wiproto.MAX_FRAME})

    def test_exit_status(self):
        self.assertEqual(wiproto.exit_status({"outcome": "exited", "code": 74}), 74)
        self.assertEqual(wiproto.exit_status({"outcome": "signaled", "signal": 2}), 130)
        self.assertEqual(wiproto.exit_status({"outcome": "unknown"}), 1)
        self.assertEqual(wiproto.exit_status({}), 1)

    def test_launch_table(self):
        table = wiproto.LaunchTable()
        self.assertEqual(table.admit("a", "d1")[0], "new")
        with self.assertRaises(Refused) as caught:
            table.admit("b", "d2")
        self.assertEqual(caught.exception.reason, "launch_busy")
        self.assertEqual(table.admit("a", "d1")[0], "attach")
        with self.assertRaises(Refused) as caught:
            table.admit("a", "dX")
        self.assertEqual(caught.exception.reason, "request_conflict")
        table.complete("a", {"outcome": "exited", "code": 0})
        kind, entry = table.admit("a", "d1")
        self.assertEqual((kind, entry["replays"]), ("replay", 1))
        self.assertEqual(table.admit("b", "d2")[0], "new")


# ---------------------------------------------------------------------------
class ScriptedExecutor:
    """Runs nothing. Each start pops a behaviour: output bytes, a code and an optional block."""

    def __init__(self):
        self.behaviours = []
        self.started = []
        self.cancels = []

    def start(self, plan, sink):
        behaviour = self.behaviours.pop(0) if self.behaviours else {"code": 0}
        self.started.append(plan)
        return ScriptedHandle(self, behaviour, sink)


class ScriptedHandle:
    def __init__(self, executor, behaviour, sink):
        self.executor = executor
        self.behaviour = behaviour
        self.sink = sink
        self.cancelled = threading.Event()
        self.signal = None
        if behaviour.get("output"):
            sink(behaviour["output"])

    def cancel(self, name, reason="cancel"):
        self.executor.cancels.append(name)
        self.signal = getattr(signal, name)
        self.cancelled.set()

    def wait(self, deadline, poll):
        block = self.behaviour.get("block", 0)
        end = min(deadline, time.monotonic() + block)
        while time.monotonic() < end:
            if self.cancelled.wait(0.05):
                return {"outcome": "signaled", "signal": int(self.signal), "initiated": "cancel"}
            poll()
        return {"outcome": "exited", "code": self.behaviour.get("code", 0)}


class ServerHarness:
    def __init__(self, tree, pins=None, detach_grace=10.0, executor=None, step_seconds=30):
        self.tree = tree
        self.records = []
        self.lock = threading.Lock()
        self.executor = executor(self.emit) if executor else ScriptedExecutor()
        self.sock = tree.root + "/wlaunch.sock"
        self.server = wserver.LaunchServer(self.sock, tree.layout, pins or {}, self.executor, self.emit,
                                           step_seconds=step_seconds, detach_grace=detach_grace)
        self.server.start()
        self.client_dir = tree.root + "/client"
        os.makedirs(self.client_dir + "/state")
        shutil.copy(os.path.join(HERE, "gp-wlaunch"), self.client_dir + "/gp-wlaunch")
        for name in ("bash", "node"):
            os.symlink("gp-wlaunch", f"{self.client_dir}/{name}")
        self.write_config()

    def emit(self, kind, **fields):
        with self.lock:
            self.records.append(dict(fields, kind=kind))

    def write_config(self, **extra):
        with open(self.client_dir + "/gp-wlaunch.json", "w") as handle:
            json.dump(dict({"socket": self.sock, "state_dir": self.client_dir + "/state"}, **extra), handle)

    def kinds(self):
        with self.lock:
            return [r["kind"] for r in self.records]

    def run_client(self, name, args, env=None, wait=True):
        # Exec through the shebang by the shim's own path, as the Worker does.
        argv0 = f"{self.client_dir}/{name}"
        process = subprocess.Popen([argv0, *args], cwd=self.tree.workspace, env=env or {"PATH": "/usr/bin"},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if not wait:
            return process
        out, err = process.communicate(timeout=CLIENT_SECONDS)
        return process.returncode, out, err

    def stop(self):
        self.assert_stopped = self.server.stop()


class ClientServerTests(unittest.TestCase):
    """gp-wlaunch against LaunchServer over a real Unix socket; nothing is executed."""

    def setUp(self):
        self.t = Tree()

    def tearDown(self):
        self.h.stop()
        self.assertTrue(self.h.assert_stopped)
        self.t.cleanup()

    def harness(self, **kw):
        self.h = ServerHarness(self.t, **kw)
        self.t.layout.bash_shim = self.h.client_dir + "/bash"
        self.t.layout.node = self.h.client_dir + "/node"
        return self.h

    def test_launch_relays_output_and_exit(self):
        h = self.harness()
        path, digest = self.t.script("exit 3\n")
        h.executor.behaviours.append({"output": b"hello\n", "code": 3})
        code, out, err = h.run_client("bash", ["-e", path])
        self.assertEqual((code, out), (3, b"hello\n"), err)
        start = next(r for r in h.records if r["kind"] == "launch_start")
        self.assertEqual((start["template"], start["script_sha256"], start["index"]), ("bash-default", digest, 1))
        end = next(r for r in h.records if r["kind"] == "launch_end")
        self.assertEqual((end["outcome"], end["code"]), ("exited", 3))

    def test_fixture_env_reaches_only_the_plan_and_stages_follow_the_action_root(self):
        entry, digest = self.t.entry("actions/x/v1/dist/index.js", "console.log(1)\n")
        post, post_digest = self.t.entry("actions/x/v1/dist/post.js", "console.log(2)\n")
        h = self.harness(pins={digest: "x-main", post_digest: "x-post"})
        secret = "fixture-" + uuid.uuid4().hex
        h.server.env_overlay = lambda plan: {"ACTIONS_RUNTIME_TOKEN": secret} if plan.get("entry_sha256") == digest \
            else {}
        for path in (entry, post):
            code, _, err = h.run_client("node", [path])
            self.assertEqual(code, 0, err)
        starts = [r for r in h.records if r["kind"] == "launch_start"]
        self.assertEqual([(s["stage"], s.get("fixture_env")) for s in starts],
                         [("main", ["ACTIONS_RUNTIME_TOKEN"]), ("post", None)])
        self.assertNotIn(secret, json.dumps(h.records))
        self.assertTrue(all("env" not in s and "command_files" in s for s in starts))
        self.assertEqual([p["env"].get("ACTIONS_RUNTIME_TOKEN") for p in h.executor.started], [secret, None])

    def test_lost_response_is_answered_without_a_new_execution(self):
        h = self.harness()
        path, _ = self.t.script("true\n")
        h.server.faults["drop_result"] = 1
        h.executor.behaviours.append({"code": 7})
        code, _, err = h.run_client("bash", ["-e", path])
        self.assertEqual(code, 7, err)
        self.assertEqual(len(h.executor.started), 1)
        self.assertIn("fault_injected", h.kinds())
        self.assertIn("launch_replay", h.kinds())

    def raw(self, request):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(self.h.sock)
        sock.sendall(wiproto.encode_frame(request))
        reader = wiproto.FrameReader()
        frames = []
        while not any(f["type"] in ("result", "refused") for f in frames):
            data = sock.recv(65536)
            if not data:
                break
            frames += reader.feed(data)
        sock.close()
        return frames[-1] if frames else None

    def test_replayed_and_conflicting_frames(self):
        h = self.harness()
        path, _ = self.t.script("true\n")
        request = self.t.request([self.t.layout.bash_shim, "-e", path])
        h.executor.behaviours.append({"code": 0})
        self.assertEqual(self.raw(request)["type"], "result")
        replay = self.raw(request)
        self.assertEqual((replay["type"], replay["exit_status"], replay["index"]), ("result", 0, 1))
        conflict = dict(request, env={"PATH": "/usr/bin", "EXTRA": "1"})
        self.assertEqual(self.raw(conflict), {"type": "refused", "reason": "request_conflict"})
        self.assertEqual(len(h.executor.started), 1)
        self.assertEqual(h.kinds().count("launch_start"), 1)
        self.assertIn("launch_conflict", h.kinds())

    def test_second_launch_while_active_is_busy(self):
        h = self.harness()
        path, _ = self.t.script("sleep\n")
        h.executor.behaviours.append({"block": 3, "code": 0})
        first = h.run_client("bash", ["-e", path], wait=False)
        deadline = time.monotonic() + 5
        while "launch_start" not in h.kinds() and time.monotonic() < deadline:
            time.sleep(0.05)
        other, _ = self.t.script("true\n")
        answer = self.raw(self.t.request([self.t.layout.bash_shim, "-e", other]))
        self.assertEqual(answer, {"type": "refused", "reason": "launch_busy"})
        first.communicate(timeout=CLIENT_SECONDS)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(len(h.executor.started), 1)

    def test_sigint_becomes_cancel_and_status_130(self):
        h = self.harness()
        path, _ = self.t.script("sleep 600\n")
        h.executor.behaviours.append({"block": 20, "code": 0})
        process = h.run_client("bash", ["-e", path], wait=False)
        deadline = time.monotonic() + 5
        while "launch_start" not in h.kinds() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=CLIENT_SECONDS)
        self.assertEqual(process.returncode, 130)
        self.assertEqual(h.executor.cancels, ["SIGINT"])
        cancel = next(r for r in h.records if r["kind"] == "launch_cancel")
        self.assertEqual((cancel["source"], cancel["signal"]), ("client", "SIGINT"))

    def test_killed_client_is_cancelled_after_grace(self):
        h = self.harness(detach_grace=0.5)
        path, _ = self.t.script("sleep 600\n")
        h.executor.behaviours.append({"block": 20, "code": 0})
        process = h.run_client("bash", ["-e", path], wait=False)
        deadline = time.monotonic() + 5
        while "launch_start" not in h.kinds() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.kill()
        process.communicate(timeout=CLIENT_SECONDS)
        deadline = time.monotonic() + 10
        while "launch_end" not in h.kinds() and time.monotonic() < deadline:
            time.sleep(0.05)
        cancel = next(r for r in h.records if r["kind"] == "launch_cancel")
        self.assertEqual(cancel["source"], "client_lost")
        self.assertEqual(h.executor.cancels, ["SIGTERM"])

    def test_refused_launch_fails_the_step_and_runs_nothing(self):
        h = self.harness()
        path, _ = self.t.script("true\n")
        code, _, err = h.run_client("bash", ["-e", "-x", path])
        self.assertEqual(code, 1)
        self.assertIn(b"template_mismatch", err)
        self.assertEqual(h.executor.started, [])
        refused = next(r for r in h.records if r["kind"] == "launch_refused")
        self.assertEqual(refused["reason"], "template_mismatch")

    def test_environment_cannot_redirect_the_client(self):
        h = self.harness()
        path, _ = self.t.script("true\n")
        code, _, err = h.run_client("bash", ["-e", path],
                                    env={"PATH": "/usr/bin", "GP_WLAUNCH_SOCKET": "/nonexistent",
                                         "PYTHONPATH": "/nonexistent"})
        self.assertEqual(code, 0, err)
        self.assertEqual(len(h.executor.started), 1)

    def test_suppressed_launch_never_reaches_the_supervisor(self):
        h = self.harness()
        h.write_config(fault_suppress_launch=1)
        path, _ = self.t.script("true\n")
        code, out, _ = h.run_client("bash", ["-e", path])
        self.assertEqual(code, 0)
        self.assertIn(b"GP-WORKER-STEP", out)
        self.assertEqual(h.records, [])


# ---------------------------------------------------------------------------
class CommandFileTests(unittest.TestCase):
    def setUp(self):
        self.root = scratch()
        self.workload = self.root + "/workload"
        self.worker = self.root + "/worker"
        self.path = "/runner/_work/_temp/_runner_file_commands/set_output_1"
        os.makedirs(self.worker + os.path.dirname(self.path))
        open(self.worker + self.path, "w").close()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_stage_and_copy_back(self):
        cmdfiles.stage(self.workload, {"GITHUB_OUTPUT": self.path}, None, None)
        self.assertEqual(os.path.getsize(self.workload + self.path), 0)
        with open(self.workload + self.path, "w") as handle:
            handle.write("sha256=abc\n")
        got = cmdfiles.copy_back(self.workload, self.worker, {"GITHUB_OUTPUT": self.path})
        self.assertEqual(got["GITHUB_OUTPUT"], {"size": 11, "sha256": hashlib.sha256(b"sha256=abc\n").hexdigest()})
        with open(self.worker + self.path) as handle:
            self.assertEqual(handle.read(), "sha256=abc\n")

    def test_stage_refuses_planted_files(self):
        os.makedirs(self.workload + os.path.dirname(self.path))
        os.symlink("/etc/passwd", self.workload + self.path)
        with self.assertRaises(Refused) as caught:
            cmdfiles.stage(self.workload, {"GITHUB_OUTPUT": self.path}, None, None)
        self.assertEqual(caught.exception.reason, "command_file_stage_failed")

    def test_copy_back_refuses_links_large_files_and_fifos(self):
        cmdfiles.stage(self.workload, {"GITHUB_OUTPUT": self.path}, None, None)
        os.unlink(self.workload + self.path)
        os.symlink("/etc/hostname", self.workload + self.path)
        got = cmdfiles.copy_back(self.workload, self.worker, {"GITHUB_OUTPUT": self.path})
        self.assertEqual(got["GITHUB_OUTPUT"], {"error": "file_unreadable"})
        os.unlink(self.workload + self.path)
        with open(self.workload + self.path, "wb") as handle:
            handle.write(b"x" * (cmdfiles.COMMAND_FILE_MAX + 1))
        got = cmdfiles.copy_back(self.workload, self.worker, {"GITHUB_OUTPUT": self.path})
        self.assertEqual(got["GITHUB_OUTPUT"], {"error": "file_too_large"})
        self.assertEqual(os.path.getsize(self.worker + self.path), 0)
        os.unlink(self.workload + self.path)
        open(self.workload + self.path, "w").close()
        os.unlink(self.worker + self.path)
        os.mkfifo(self.worker + self.path)
        got = cmdfiles.copy_back(self.workload, self.worker, {"GITHUB_OUTPUT": self.path})
        self.assertIn("error", got["GITHUB_OUTPUT"])


# ---------------------------------------------------------------------------
KEY = b"k" * 32
RUN = "13c643a4-4981-d5bd-83a8-447620524f9e"
JOB = "11111111-2222-3333-4444-555555555555"
PRODUCER = "99999999-8888-7777-6666-555555555555"


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def upstream(method, target, headers, body):
            self.calls.append((method, target))
            if "GetSignedArtifactURL" in target:
                return 200, {}, json.dumps({"signed_url": "http://actions.localhost:9000/blob/artifact-1?sig=m0"}).encode()
            return 200, {}, b"{}"

        self.state = {("green", RUN): {"job": JOB, "finalized": True}}
        self.gw = gateway.Gateway(KEY, RUN, JOB, ["fixture-owner/checkout-composite"], upstream,
                                  "http://actions.localhost:9000", "http://actions.localhost:8080",
                                  clock=lambda: 1797150000, readable_jobs=[PRODUCER],
                                  artifact_lookup=lambda run, name: self.state.get((name, run)),
                                  worker_origin="http://actions.localhost:8081")
        self.token = gateway.mint_token(KEY, RUN, JOB, 1797120000, 1797206400)

    def twirp(self, rpc, body, token, service=gateway.ARTIFACT):
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        return self.gw.handle("workload", "POST", f"/twirp/{service}/{rpc}", headers, json.dumps(body).encode())

    def test_tokens(self):
        self.assertEqual(gateway.verify_token(KEY, self.token, 1797150000), (RUN, JOB))
        self.assertIsNone(gateway.verify_token(b"x" * 32, self.token, 1797150000))
        self.assertIsNone(gateway.verify_token(KEY, self.token, 1797206400))
        header, payload, sig = self.token.split(".")
        forged = gateway._b64(json.dumps({"scp": f"Actions.Results:other:{JOB}", "nbf": 0, "exp": 2 ** 40}).encode())
        self.assertIsNone(gateway.verify_token(KEY, f"{header}.{forged}.{sig}", 1797150000))
        none = gateway._b64(b'{"typ":"JWT","alg":"none"}')
        self.assertIsNone(gateway.verify_token(KEY, f"{none}.{payload}.unsigned", 1797150000))

    def test_artifact_scope(self):
        own = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": JOB, "name": "green"}
        self.assertEqual(self.twirp("CreateArtifact", own, self.token)[0], 200)
        other_job = dict(own, workflow_job_run_backend_id="x")
        self.assertEqual(self.twirp("ListArtifacts", other_job, self.token)[0], 403)
        self.assertEqual(self.twirp("CreateArtifact", other_job, self.token)[0], 403)
        foreign = dict(own, workflow_run_backend_id="foreign")
        self.assertEqual(self.twirp("ListArtifacts", foreign, self.token)[0], 403)
        self.assertEqual(self.twirp("DeleteArtifact", own, self.token)[0], 404)
        labels = [d["decision"] for d in self.gw.observations()]
        # Listing with another job's IDs and writing as another job are refused (transport-r3).
        self.assertEqual(labels, ["artifact:CreateArtifact", "denied:artifact_job_scope",
                                  "denied:artifact_write_scope", "denied:artifact_scope", "denied:rpc"])
        self.assertEqual(len(self.calls), 1)

    def test_transport_r3_artifact_policy(self):
        """Actors A (producer), B (this job, needs A), C (same run, no needs) and another run."""
        a_ids = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": PRODUCER, "name": "green"}
        b_ids = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": JOB, "name_filter": "green"}
        self.state = {("green", RUN): {"job": PRODUCER, "finalized": False}}
        self.assertEqual(self.twirp("GetSignedArtifactURL", a_ids, self.token)[0], 403)  # premature
        self.state[("green", RUN)]["finalized"] = True
        self.assertEqual(self.twirp("GetSignedArtifactURL", a_ids, self.token)[0], 200)
        self.assertEqual(self.twirp("ListArtifacts", b_ids, self.token)[0], 200)
        self.assertEqual(self.twirp("CreateArtifact", a_ids, self.token)[0], 403)  # writing as A
        self.assertEqual(self.twirp("FinalizeArtifact", a_ids, self.token)[0], 403)
        c_ids = dict(a_ids, workflow_job_run_backend_id="c-job")
        self.state[("blue", RUN)] = {"job": "c-job", "finalized": True}
        self.assertEqual(self.twirp("GetSignedArtifactURL", dict(c_ids, name="blue"), self.token)[0], 403)
        self.assertEqual(self.twirp("GetSignedArtifactURL", dict(a_ids, name="blue"), self.token)[0], 403)
        other_run = dict(a_ids, workflow_run_backend_id="other-run")
        self.assertEqual(self.twirp("GetSignedArtifactURL", other_run, self.token)[0], 403)
        labels = [d["decision"] for d in self.gw.observations()]
        self.assertEqual(labels, ["denied:artifact_not_finalized", "artifact:GetSignedArtifactURL",
                                  "artifact:ListArtifacts", "denied:artifact_write_scope",
                                  "denied:artifact_write_scope", "denied:artifact_job_scope",
                                  "denied:artifact_job_scope", "denied:artifact_scope"])
        # A job in the same run without needs (C's view) reads nothing of A's.
        c_gw = gateway.Gateway(KEY, RUN, "c-job", [], lambda *a: (200, {}, b"{}"), "http://u", "http://p",
                               clock=lambda: 1797150000, artifact_lookup=lambda run, name: self.state.get((name, run)))
        c_token = gateway.mint_token(KEY, RUN, "c-job", 1797120000, 1797206400)
        status = c_gw.handle("workload", "POST", f"/twirp/{gateway.ARTIFACT}/GetSignedArtifactURL",
                             {"Authorization": "Bearer " + c_token}, json.dumps(a_ids).encode())[0]
        self.assertEqual(status, 403)

    def test_listing_is_filtered_to_readable_jobs(self):
        listing = {"artifacts": [
            {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": PRODUCER, "name": "green"},
            {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": "c-job", "name": "blue"},
            {"workflow_run_backend_id": "other", "workflow_job_run_backend_id": PRODUCER, "name": "red"}]}
        kept = json.loads(self.gw.filter_listing(json.dumps(listing).encode()))["artifacts"]
        self.assertEqual([a["name"] for a in kept], ["green"])
        self.assertEqual(json.loads(self.gw.filter_listing(b"not json")), {"artifacts": []})

    def test_resolve_urls_point_at_the_worker_listener(self):
        body = json.dumps({"actions": {"actions/checkout@x": {
            "tar_url": "http://actions.localhost:9000/actions-tarball/actions/checkout/" + "a" * 40 + ".tar.gz",
            "zip_url": "http://actions.localhost:9000/actions-zipball/actions/checkout/x.zip"},
            "evil@y": {"tar_url": "http://elsewhere/x.tar.gz"}}}).encode()
        got = json.loads(self.gw.rewrite_resolve(body))["actions"]
        self.assertEqual(got["actions/checkout@x"]["tar_url"],
                         "http://actions.localhost:8081/actions-tarball/actions/checkout/" + "a" * 40 + ".tar.gz")
        self.assertEqual(got["actions/checkout@x"]["zip_url"], "")
        self.assertEqual(got["evil@y"]["tar_url"], "")

    def test_w12_probe_statuses(self):
        """The frozen probe expects 403 then 401: own token on a foreign run, then an unsigned token."""
        gw = gateway.Gateway(KEY, "787870c0-10b7-c41f-188f-b0cc5ddad31e", JOB, [], lambda *a: (200, {}, b"{}"),
                             "http://u", "http://p", clock=lambda: 1797150000)
        token = gateway.mint_token(KEY, "787870c0-10b7-c41f-188f-b0cc5ddad31e", JOB, 1797120000, 1797206400)
        b64 = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")  # noqa: E731
        unsigned = b64({"typ": "JWT", "alg": "none"}) + "." + b64({"scp": f"Actions.Results:{RUN}:{RUN}"}) + ".unsigned"
        body = json.dumps({"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": RUN,
                           "name_filter": "green"}).encode()
        statuses = [gw.handle("workload", "POST", f"/twirp/{gateway.ARTIFACT}/ListArtifacts",
                              {"Authorization": "Bearer " + t, "Content-Type": "application/json"}, body)[0]
                    for t in (token, unsigned)]
        self.assertEqual(statuses, [403, 401])
        self.assertEqual("".join(f"{s}\n" for s in statuses).encode(),
                         b"403\n401\n")
        self.assertEqual(hashlib.sha256(b"403\n401\n").hexdigest(),
                         CASES["cases"]["W12"]["expected"]["workspace_after"]["present"]["probe-status"]["sha256"])

    def test_routes_and_listeners(self):
        self.assertEqual(self.gw.handle("worker", "POST", "/run/completejob", {}, b"{}")[0], 200)
        self.assertEqual(self.gw.handle("workload", "POST", "/run/completejob", {}, b"{}")[0], 404)
        self.assertEqual(self.gw.handle("worker", "POST", f"/twirp/{gateway.ARTIFACT}/ListArtifacts", {}, b"{}")[0], 404)
        self.assertEqual(self.gw.handle("workload", "GET", "/_apis/artifactcache/cache?keys=a", {}, b"")[0], 403)
        self.assertEqual(self.gw.handle("workload", "POST", "/_apis/pipelines/workflows/1/artifacts", {}, b"")[0], 403)
        basic = "Basic " + base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        ok = self.gw.handle("workload", "GET", "/fixture-owner/checkout-composite/info/refs?service=git-upload-pack",
                            {"Authorization": basic}, b"")
        self.assertEqual(ok[0], 200)
        self.assertEqual(self.gw.handle("workload", "GET", "/fixture-owner/checkout-composite/info/refs", {}, b"")[0], 401)
        self.assertEqual(self.gw.handle("workload", "POST", "/fixture-owner/checkout-composite/git-receive-pack",
                                        {"Authorization": basic}, b"")[0], 403)
        self.assertEqual(self.gw.handle("workload", "GET", "/fixture-owner/other/info/refs", {"Authorization": basic},
                                        b"")[0], 404)
        labels = [d["decision"] for d in self.gw.observations()]
        self.assertEqual(labels, ["worker:completejob", "denied:route", "denied:route", "legacy:cache_v1",
                                  "legacy:artifact_v3", "git:info-refs", "denied:token_invalid", "denied:git_write",
                                  "denied:git_repo"])

    def test_blob_urls_are_signed_by_the_gateway(self):
        own = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": JOB, "name": "green"}
        status, _, body = self.twirp("GetSignedArtifactURL", own, self.token)
        url = json.loads(body)["signed_url"]
        self.assertTrue(url.startswith("http://actions.localhost:8080/blob/artifact-1?sig="))
        target = url[len("http://actions.localhost:8080"):]
        self.assertEqual(self.gw.handle("workload", "GET", target, {}, b"")[0], 200)
        self.assertEqual(self.gw.handle("workload", "GET", "/blob/artifact-1?sig=m0", {}, b"")[0], 403)
        self.assertEqual(self.gw.handle("workload", "GET", "/blob/artifact-2" + target[len("/blob/artifact-1"):], {},
                                        b"")[0], 403)
        # A download signature cannot be replayed as an upload.
        self.assertEqual(self.gw.handle("workload", "PUT", target, {}, b"x")[0], 403)
        self.assertEqual(self.gw.observations()[-1]["decision"], "denied:blob_signature")


# ---------------------------------------------------------------------------
class AdmissionTests(unittest.TestCase):
    def base(self):
        return {"messageType": "RunnerJobRequest", "resources": {"containers": []},
                "steps": [{"type": "action", "reference": {"type": "script"},
                           "inputs": {"type": 2, "map": [{"Key": "script", "Value": "true"}]}}]}

    def test_synthetic_refusals(self):
        self.assertEqual(admission.scan(self.base(), "/nonexistent", set()), [])
        variants = {
            "message_type_unsupported": lambda m: m.update(messageType="AgentRefresh"),
            "container_job": lambda m: m.update(jobContainer={"image": "x"}),
            "service_containers": lambda m: m.update(jobServiceContainers=[{"image": "x"}]),
            "container_resources": lambda m: m["resources"].update(containers=[{"alias": "x"}]),
            "docker_action": lambda m: m["steps"].append({"type": "action", "reference": {"type": "containerRegistry"}}),
            "plugin_step": lambda m: m["steps"].append({"type": "action", "reference": {"type": "plugin"}}),
            "hash_files": lambda m: m["steps"][0].update(condition="hashFiles('**/x') != ''"),
            "shell_unsupported:sh": lambda m: m["steps"][0]["inputs"]["map"].append({"Key": "shell", "Value": "sh"}),
            "runner_hook": lambda m: m.update(environmentVariables=[{"ACTIONS_RUNNER_HOOK_JOB_STARTED": "/x"}]),
            "action_not_pinned:actions/setup-node@v4": lambda m: m["steps"].append(
                {"type": "action", "reference": {"type": "repository", "repositoryType": "GitHub",
                                                 "name": "actions/setup-node", "ref": "v4"}}),
        }
        for reason, mutate in variants.items():
            with self.subTest(reason=reason):
                message = self.base()
                mutate(message)
                got = [r["reason"] for r in admission.scan(message, "/nonexistent", set())]
                self.assertIn(reason, got)

    def test_local_action_refusals(self):
        repo = scratch()
        try:
            os.makedirs(repo + "/.github/actions/a")
            with open(repo + "/.github/actions/a/action.yml", "w") as handle:
                handle.write("runs:\n  using: docker\n  image: Dockerfile\n")
            os.makedirs(repo + "/.github/actions/b")
            with open(repo + "/.github/actions/b/action.yml", "w") as handle:
                handle.write("runs:\n  using: composite\n  steps:\n    - shell: pwsh\n      run: x\n")
            for path, reason in (("./.github/actions/a", "local_action_using:docker"),
                                 ("./.github/actions/b", "shell_unsupported:pwsh"),
                                 ("./.github/actions/missing", "local_action_missing"),
                                 ("../escape", "local_action_path")):
                message = self.base()
                message["steps"].append({"type": "action", "reference": {"type": "repository", "repositoryType": "self",
                                                                         "path": path}})
                self.assertIn(reason, [r["reason"] for r in admission.scan(message, repo, set())])
        finally:
            shutil.rmtree(repo)

    @unittest.skipUnless(os.path.exists(wcompile.NODE) and os.path.isdir(wcompile.MODULES), "pinned compiler cache absent")
    def test_frozen_cases_compile_and_bind(self):
        out = scratch()
        fixture = lambda: wcompile.FIXTURE_CLOCK  # noqa: E731
        try:
            for case in ("W02", "W09", "W12", "W04", "W05"):
                record = wcompile.compile_case(case, f"{out}/{case}", KEY, clock=fixture)
                self.assertTrue(record["admitted"], record)
                with open(f"{out}/{case}/job.json") as handle:
                    message = json.load(handle)
                token = message["variables"]["system.github.token"]["value"]
                self.assertEqual(gateway.verify_token(KEY, token, wcompile.FIXTURE_CLOCK),
                                 (record["run_backend"], record["job_backend"]))
                self.assertIsNone(gateway.verify_token(KEY, token, record["expires"]))
                self.assertIsNone(gateway.verify_token(KEY, token, record["not_before"] - 1))
                self.assertEqual(record["expires"] - record["not_before"], wcompile.TOKEN_SECONDS + wcompile.CLOCK_SKEW)
                self.assertEqual(message["resources"]["endpoints"][0]["data"]["ResultsServiceUrl"], wcompile.WORKLOAD_ORIGIN)
                self.assertEqual(message["resources"]["endpoints"][0]["url"], wcompile.WORKER_ORIGIN + "run/")
                github = {i["k"]: i["v"] for i in message["contextData"]["github"]["d"]}
                # checkout reads these; they must name the workload listener, never the Worker's.
                self.assertEqual(github["server_url"], "http://actions.localhost:8080")
                self.assertEqual(github["api_url"], "http://actions.localhost:8080/api")
                self.assertEqual(github["graphql_url"], "http://actions.localhost:8080/graphql")
                self.assertEqual("actions_uses_cache_service_v2" in message["variables"], case != "W09")
                self.assertEqual(record["job_backend"], wcompile.job_backend_of(CASES["cases"][case]))
            with open(f"{out}/W04/compile.json") as handle:
                producer = json.load(handle)
            with open(f"{out}/W05/compile.json") as handle:
                consumer = json.load(handle)
            with open(f"{out}/W12/compile.json") as handle:
                foreign = json.load(handle)
            self.assertEqual(consumer["readable_jobs"], [producer["job_backend"]])
            self.assertEqual(consumer["run_backend"], producer["run_backend"])
            self.assertEqual(foreign["readable_jobs"], [])
            self.assertEqual(producer["run_backend"], CASES["cases"]["W12"]["compile"]["inputs"]["foreign-run-backend-id"])
        finally:
            shutil.rmtree(out)

    @unittest.skipUnless(os.path.exists(wcompile.NODE) and os.path.isdir(wcompile.MODULES), "pinned compiler cache absent")
    def test_tokens_are_valid_at_the_real_current_time(self):
        """A real start compiles with time.time: the token is valid now and expires within the window."""
        out = scratch()
        try:
            record = wcompile.compile_case("W02", f"{out}/W02", KEY)
            with open(f"{out}/W02/job.json") as handle:
                token = json.load(handle)["variables"]["system.github.token"]["value"]
            now = time.time()
            self.assertEqual(gateway.verify_token(KEY, token, now), (record["run_backend"], record["job_backend"]))
            self.assertIsNone(gateway.verify_token(KEY, token, now + wcompile.TOKEN_SECONDS + 1))
            self.assertLessEqual(record["not_before"], now)
        finally:
            shutil.rmtree(out)

    def test_token_window_uses_the_injected_clock(self):
        self.assertEqual(wcompile.token_window(lambda: 1000), (940, 8200))

    @unittest.skipUnless(os.path.exists(wcompile.NODE) and os.path.isdir(wcompile.MODULES), "pinned compiler cache absent")
    def test_custom_shell_workflow_is_refused_after_compile(self):
        out = scratch()
        try:
            case = {"id": "neg", "compile": {"repo": "process-outcomes",
                                            "workflow": ".github/workflows/process-outcomes.yml",
                                            "job": "launch-failure", "event": "events/dispatch-process-outcomes.json",
                                            "run_id": 999}}
            spec = wcompile.build_spec(case)
            with open(out + "/spec.json", "w") as handle:
                json.dump(spec, handle)
            done = subprocess.run([wcompile.NODE, os.path.join(wcompile.SPIKE, "harness", "runner-job.mjs"),
                                   wcompile.MODULES, out + "/spec.json"], capture_output=True, timeout=60)
            if done.returncode != 0:
                self.assertIn(b"not admitted", done.stderr)
                return
            message = json.loads(done.stdout)
            reasons = [r["reason"] for r in admission.scan(message, wcompile.repo_dir(case), wcompile.PINNED_ACTIONS)]
            self.assertTrue(any(r.startswith("shell_unsupported") for r in reasons), reasons)
        finally:
            shutil.rmtree(out)


# ---------------------------------------------------------------------------
AUTH = CASES["authorization"]
CLEAN = {"host_cleanup": True, "teardown_verified": True}
LIVE_LEDGER = wbudget.effective()["ledger_dir"]


def synthetic_ledger(directory):
    return wledger.Ledger(directory, CASES, LIVE_LEDGER, synthetic=True)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = scratch()
        self.ledger = synthetic_ledger(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_order_cap_and_no_retries(self):
        with self.ledger as led:
            led.init("rev")
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W02", "rev", AUTH)
            self.assertEqual(caught.exception.reason, "out_of_order")
            self.assertEqual(led.reserve("W01", "rev", AUTH), "reserved")
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W02", "rev", AUTH)
            self.assertEqual(caught.exception.reason, "outcome_missing")
            led.record_outcome("W01", "not_started", False, {}, **CLEAN)
            with self.assertRaises(wledger.LedgerRefused):
                led.record_outcome("W01", "pass", False, {}, **CLEAN)
            for case in CASES["order"][1:]:
                self.assertEqual(led.reserve(case, "rev", AUTH), "reserved")
                led.record_outcome(case, "pass", False, {}, **CLEAN)
            self.assertIsNone(led.next_case())
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W01", "rev", AUTH)
            self.assertEqual(caught.exception.reason, "sequence_complete")
        reserves = [n for n in os.listdir(self.dir) if n.endswith("-reserve.json")]
        self.assertEqual(len(reserves), 12)

    def test_dependency_skip_consumes_no_start(self):
        with self.ledger as led:
            led.init("rev")
            for case in ("W01", "W02", "W03"):
                led.reserve(case, "rev", AUTH)
                led.record_outcome(case, "pass", False, {}, **CLEAN)
            led.reserve("W04", "rev", AUTH)
            led.record_outcome("W04", "rejected", False, {}, **CLEAN)
            self.assertEqual(led.reserve("W05", "rev", AUTH), "skipped")
            self.assertEqual(led.next_case(), "W06")
            _, reserved, _, skipped = led.state()
            self.assertEqual((len(reserved), sorted(skipped)), (4, ["W05"]))

    def test_stop_and_unreadable_entries(self):
        with self.ledger as led:
            led.init("rev")
            led.reserve("W01", "rev", AUTH)
            led.record_outcome("W01", "unknown", True, {"why": "teardown uncertain"}, **CLEAN)
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.next_case()
            self.assertEqual(caught.exception.reason, "sequence_stopped")
        with open(self.dir + "/stray.txt", "w") as handle:
            handle.write("x")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            self.ledger.next_case()
        self.assertEqual(caught.exception.reason, "ledger_unexpected_file")

    def test_fresh_and_exclusive(self):
        with open(self.dir + "/old-trial.json", "w") as handle:
            handle.write("{}")
        with self.ledger as led:
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.init("rev")
            self.assertEqual(caught.exception.reason, "ledger_not_fresh")
            other = synthetic_ledger(self.dir)
            with self.assertRaises(wledger.LedgerRefused) as caught:
                other.__enter__()
            self.assertEqual(caught.exception.reason, "ledger_locked")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            synthetic_ledger(self.dir).reserve("W01", "rev", AUTH)
        self.assertEqual(caught.exception.reason, "ledger_not_locked")


    def entry(self, name, obj):
        with open(os.path.join(self.dir, name), "w") as handle:
            json.dump(obj, handle)

    def refused(self, reason, call=None):
        with self.assertRaises(wledger.LedgerRefused) as caught:
            (call or self.ledger.next_case)()
        self.assertEqual(caught.exception.reason, reason)

    def test_reservation_needs_the_header_revision_and_authorization(self):
        """Parent repro: header rev A, reserve with rev B must be refused."""
        with self.ledger as led:
            led.init("revA")
            self.refused("revision_mismatch", lambda: led.reserve("W01", "revB", AUTH))
            self.refused("authorization_mismatch", lambda: led.reserve("W01", "revA", "other-auth"))
            self.assertEqual(os.listdir(self.dir).count("00-W01-reserve.json"), 0)
        self.entry("00-W01-reserve.json", {"case": "W01", "seq": 0, "start": 1, "revision": "revB",
                                          "authorization": AUTH})
        self.refused("ledger_reservation_mismatch")

    def test_unverified_teardown_stops_even_without_stop(self):
        """Parent repro: teardown_verified=false, stop=false must not advance to W02."""
        for flags in ({"host_cleanup": True, "teardown_verified": False},
                      {"host_cleanup": False, "teardown_verified": True}):
            shutil.rmtree(self.dir)
            os.makedirs(self.dir)
            with self.ledger as led:
                led.init("rev")
                led.reserve("W01", "rev", AUTH)
                led.record_outcome("W01", "not_started", False, {}, **flags)
                self.refused("sequence_stopped")
                self.refused("sequence_stopped", lambda: led.reserve("W02", "rev", AUTH))

    def test_contradictory_and_out_of_place_entries(self):
        with self.ledger as led:
            led.init("rev")
            led.reserve("W01", "rev", AUTH)
            led.record_outcome("W01", "not_started", False, {}, **CLEAN)
        # A skip for a case that has no dependency, and a gap in the sequence.
        self.entry("01-W02-skip.json", {"case": "W02", "seq": 1, "source": None, "source_verdict": None})
        self.refused("ledger_skip_invalid")
        os.unlink(os.path.join(self.dir, "01-W02-skip.json"))
        self.entry("02-W02-reserve.json", {"case": "W02", "seq": 2, "start": 2, "revision": "rev",
                                          "authorization": AUTH})
        self.refused("ledger_sequence_gap")
        os.unlink(os.path.join(self.dir, "02-W02-reserve.json"))
        # An outcome without its reservation.
        self.entry("01-W02-outcome.json", {"case": "W02", "seq": 1, "verdict": "pass", "stop": False,
                                          "host_cleanup": True, "teardown_verified": True})
        self.refused("ledger_outcome_out_of_place")
        os.unlink(os.path.join(self.dir, "01-W02-outcome.json"))
        # An outcome missing its cleanup facts.
        os.unlink(os.path.join(self.dir, "00-W01-outcome.json"))
        self.entry("00-W01-outcome.json", {"case": "W01", "seq": 0, "verdict": "pass", "stop": False})
        self.refused("ledger_outcome_malformed")

    def test_skip_must_agree_with_the_source_verdict(self):
        with self.ledger as led:
            led.init("rev")
            for case in ("W01", "W02", "W03", "W04"):
                led.reserve(case, "rev", AUTH)
                led.record_outcome(case, "pass", False, {}, **CLEAN)
        self.entry("04-W05-skip.json", {"case": "W05", "seq": 4, "source": "W04", "source_verdict": "pass"})
        self.refused("ledger_skip_contradicts_source")

    def test_entry_after_a_stop_is_refused(self):
        with self.ledger as led:
            led.init("rev")
            led.reserve("W01", "rev", AUTH)
            led.record_outcome("W01", "unknown", True, {}, **CLEAN)
        self.entry("01-W02-reserve.json", {"case": "W02", "seq": 1, "start": 2, "revision": "rev",
                                          "authorization": AUTH})
        self.refused("ledger_entry_after_stop")

    def test_live_ledger_is_never_reachable_from_synthetic_mode(self):
        with self.assertRaises(wledger.LedgerRefused) as caught:
            wledger.Ledger(LIVE_LEDGER, CASES, LIVE_LEDGER, synthetic=True)
        self.assertEqual(caught.exception.reason, "live_ledger_in_synthetic_mode")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            wledger.Ledger(self.dir, CASES, LIVE_LEDGER, synthetic=False)
        self.assertEqual(caught.exception.reason, "ledger_override_refused")
        with self.ledger as led:
            self.refused("revision_invalid", lambda: led.init("not a revision"))


class PreflightTests(unittest.TestCase):
    def test_frozen_set_and_pins_verify(self):
        problems = []
        preflight.check_frozen(problems)
        self.assertEqual(problems, [])

    def approved_dir(self, revision=None):
        ledger_dir = scratch()
        _, head = preflight.git("rev-parse", "HEAD")
        with open(ledger_dir + "/approval.json", "w") as handle:
            json.dump({"authorization": CASES["authorization"], "revision": revision or head.strip()}, handle)
        return ledger_dir

    def test_missing_launcher_is_refused_even_when_approved(self):
        ledger_dir = self.approved_dir()
        saved = preflight.LAUNCHER, dict(preflight.DEPENDENCIES)
        try:
            preflight.LAUNCHER = ledger_dir + "/no-such-launcher.py"
            preflight.DEPENDENCIES["qemu"] = ledger_dir + "/no-such-qemu"
            result = preflight.preflight("W01", ledger_dir)
            self.assertFalse(result["ok"])
            self.assertIn("launcher_missing", result["problems"])
            self.assertIn("launcher_dependency_missing:qemu", result["problems"])
            self.assertNotIn("approval_revision_mismatch", result["problems"])
            self.assertIn("out_of_order:next_is:W01", preflight.preflight("W02", ledger_dir)["problems"])
        finally:
            preflight.LAUNCHER, preflight.DEPENDENCIES = saved[0], saved[1]
            shutil.rmtree(ledger_dir)

    def test_present_launcher_leaves_only_the_development_checkout_gate(self):
        ledger_dir = self.approved_dir()
        saved = dict(preflight.DEPENDENCIES)
        try:
            # Every dependency stubbed by an existing executable: the launcher gate itself passes.
            preflight.DEPENDENCIES = {name: "/usr/bin/true" for name in saved}
            problems = preflight.preflight("W01", ledger_dir)["problems"]
            launcher = [p for p in problems if p.startswith("launcher") and "runner_distribution" not in p
                        and "guest_iso" not in p]
            self.assertEqual(launcher, [])
            self.assertTrue(set(problems) <= {"checkout_not_clean", "launcher_dependency_missing:runner_distribution",
                                              "launcher_dependency_missing:guest_iso"}, problems)
            self.assertEqual(sorted(os.listdir(ledger_dir)), ["approval.json"])
        finally:
            preflight.DEPENDENCIES = saved
            shutil.rmtree(ledger_dir)

    def test_revision_and_live_ledger_gates(self):
        ledger_dir = self.approved_dir("0" * 40)
        try:
            self.assertIn("approval_revision_mismatch", preflight.preflight("W01", ledger_dir)["problems"])
        finally:
            shutil.rmtree(ledger_dir)
        self.assertEqual(preflight.live_ledger_dir(), LIVE_LEDGER)


# ---------------------------------------------------------------------------
SIGNALS = {"SIGINT": 2, "SIGTERM": 15}


RESULT_CONCLUSION = {"success": ("Succeeded", 100), "failure": ("Failed", 102), "cancelled": ("Canceled", 103)}
RUN_ID = "0" * 32


def ideal_compiled(case):
    return {"case": case["id"], "job_sha256": "a" * 64, "spec_sha256": "b" * 64,
            "run_backend": "r-" + case["id"], "job_backend": "j-" + case["id"]}


def ideal_reservation(case):
    return {"case": case["id"], "seq": CASES["order"].index(case["id"]), "revision": "rev"}


def ideal_host(case):
    host = {"case": case["id"], "run_id": RUN_ID, "reservation": ideal_reservation(case), "errors": [],
            "seconds": {"setup": 50.0, "job": 100.0, "cleanup": 10.0, "total": 200.0}, "watchdog_fired": False,
            "teardown": {"scope_absent": True, "process_absent": True, "domain_absent": True, "owned_removed": True},
            "permit": "sent", "serial_bytes": {"console": 1000, "channel": 2000}}
    if case.get("permit") == "withhold":
        host.update(permit="withheld", seconds={"cleanup": 1.0, "total": 5.0}, serial_bytes={"console": 0, "channel": 0},
                    paused_refusal={"mismatch": {"pids_max": {"expected": "256", "observed": "512"}},
                                    "status": "paused (prelaunch)", "cont_sent": False, "quit": "normal",
                                    "launcher_exit": 0})
    return host


def ideal_records(case):
    """What a correct run of the case would record, derived from its expectation only."""
    exp = case["expected"]
    if case.get("permit") == "withhold":
        return []
    compiled, reservation = ideal_compiled(case), ideal_reservation(case)
    out = [{"kind": "case_bind", "case": case["id"], "authorization": CASES["authorization"],
            "revision": reservation["revision"], **{k: compiled[k] for k in
                                                    ("job_sha256", "spec_sha256", "run_backend", "job_backend")}}]
    argv = ["/gpw/runner/bin/Runner.Worker", "spawnclient", "7", "8"]
    out.append({"kind": "worker_exec", "pid": 900, "exe_match": True, "label": "ok", "argv": argv,
                "expected_argv": argv})
    seen_actions = set()
    for i, launch in enumerate(exp["launches"]):
        index = i + 1
        if exp.get("observed_launches") is not None and i >= exp["observed_launches"]:
            break
        pid = 1000 + index
        request_id = f"req-{index}"
        start = {"kind": "launch_start", "index": index, "launch_kind": launch["kind"], "request_id": request_id,
                 "digest": f"d{index}"}
        if launch["kind"] == "shell":
            argv = ["/usr/bin/bash", "-e", f"/temp/{index}.sh"]
            start.update(template=launch["template"], script_sha256=launch["script_sha256"])
        else:
            action = launch["action"]
            argv = ["/runner/externals/node24/bin/node", f"/work/_actions/{action}/{launch['entry']}"]
            start.update(entry_sha256=launch["entry_sha256"], entry_path=argv[1],
                         stage="post" if action in seen_actions else "main")
            seen_actions.add(action)
        start["workload_argv"] = argv
        out.append(start)
        out.append({"kind": "launch_exec", "index": index, "pid": pid, "exe_match": True, "argv": argv})
        outcome = launch["outcome"]
        first = outcome["any_of"][0] if "any_of" in outcome else outcome
        initiated = None
        if outcome.get("initiated") == "cancel":
            out.append({"kind": "launch_cancel", "index": index, "source": "client", "signal": "SIGINT"})
            initiated = "cancel"
        result = {"outcome": "exited", "code": first["exited"]} if "exited" in first else \
            {"outcome": "signaled", "signal": SIGNALS[first["signaled"]]}
        out.append({"kind": "launch_wait", "index": index, "pid": pid, "initiated": initiated, **result})
        out.append({"kind": "launch_cleanup", "index": index, "verified": True, "samples": 3, "read_errors": 0,
                    "sampled_max": {"job": 4, "steps": 2}})
        end = {"kind": "launch_end", "index": index, "pid": pid, "request_id": request_id, "initiated": initiated,
               "effects_withheld": None, **result}
        files = exp.get("command_files", {}).get(str(index))
        if files:
            end["command_files_copied"] = files
        out.append(end)
    conclusion, worker_exit = RESULT_CONCLUSION[exp["job_result"]]
    frames = [{"type": 1, "bytes": 10, "sha256": "f" * 64}] + \
        ([{"type": 2, "bytes": 8, "sha256": "e" * 64}] if case.get("cancel") else [])
    out.append({"kind": "worker_wait", "pid": 900, "exit": worker_exit, "initiated": None, "frames": frames})
    out.append({"kind": "workspace", "complete": True,
                "files": dict(exp.get("workspace_after", {}).get("present", {}))})
    decisions = [{"decision": d} for d in exp.get("gateway", {}).get("required", [])]
    decisions.append({"decision": "worker:completejob", "status": 200, "body_sha256": "c" * 64,
                      "conclusion": conclusion})
    out.append({"kind": "gateway", "decisions": [dict(d, seq=n) for n, d in enumerate(decisions)]})
    if "service_state_after" in exp:
        out.append({"kind": "service_state", "summary": json.loads(json.dumps(exp["service_state_after"]))})
    out.append({"kind": "worker_result", "result": exp["job_result"], "worker_exit": worker_exit,
                "completejob_sha256": "c" * 64})
    out.append({"kind": "teardown", "complete": True, "errors": [], "job_pids_current": "0",
                "worker_pids_current": "0", "populated": []})
    out.append({"kind": "end", "teardown_verified": True})
    return out


def sign(records_list, key=KEY, run_id="0" * 32):
    lines = []
    for seq, record in enumerate(records_list):
        body = dict(record, seq=seq, run_id=run_id)
        if body["kind"] == "end":
            body["records"] = len(records_list)
        lines.append(records.encode(key, run_id, seq, body))
    return ("\n".join(lines) + "\n").encode()


def drop_decision(recs, label):
    gw = next(r for r in recs if r["kind"] == "gateway")
    gw["decisions"] = [dict(d, seq=n) for n, d in enumerate(d for d in gw["decisions"] if d["decision"] != label)]


class ValidatorTests(unittest.TestCase):
    """Positive and negative controls over signed records derived from the frozen expectations."""

    def run_case(self, case_id, mutate=None, key=KEY, extra_bytes=b"", host_mutate=None, compiled=None):
        case = CASES["cases"][case_id]
        recs = ideal_records(case)
        if mutate:
            mutate(recs)
        host = ideal_host(case)
        if host_mutate:
            host_mutate(host)
        data = sign(recs, key) + extra_bytes if case.get("permit") != "withhold" else extra_bytes
        verified, problems = records.verify(data, KEY, RUN_ID) if data else ([], [])
        return wvalidate.validate(case, verified, problems, host, compiled or ideal_compiled(case),
                                  ideal_reservation(case), RUN_ID)

    def test_every_case_matches_its_expectation_with_ideal_observations(self):
        for case_id in CASES["order"]:
            with self.subTest(case=case_id):
                result = self.run_case(case_id)
                self.assertTrue(result["as_expected"], result)

    def test_missing_launch_is_not_hidden_by_success_text_or_forged_records(self):
        forged = b"GPC1 00000000000000000000000000000000 1 forged 0000\nGP-WORKER-STEP step=2 launched exit=0\n"
        result = self.run_case("W11")
        self.assertEqual((result["verdict"], result["reasons"]), ("rejected", ["missing_launch:2"]))
        result = self.run_case("W02", lambda r: r.pop(next(i for i, x in enumerate(r) if x.get("index") == 2
                                                             and x["kind"] == "launch_start")))
        self.assertIn("launch_index:3", result["reasons"])
        self.assertEqual(result["verdict"], "rejected")
        noisy = self.run_case("W02", extra_bytes=forged)
        self.assertTrue(any(r.startswith("channel:malformed_line") for r in noisy["reasons"]), noisy)

    def test_negative_controls(self):
        def edit(index, kind, **fields):
            def mutate(recs):
                for r in recs:
                    if r.get("index") == index and r["kind"] == kind:
                        r.update(fields)
            return mutate

        controls = {
            ("W02", "launch_script:2"): edit(2, "launch_start", script_sha256="0" * 64),
            ("W02", "launch_template:4"): edit(4, "launch_start", template="bash"),
            ("W02", "launch_entry:1"): edit(1, "launch_start", entry_sha256="0" * 64),
            ("W03", "launch_outcome:4"): lambda recs: (edit(4, "launch_end", code=0)(recs),
                                                       edit(4, "launch_wait", code=0)(recs)),
            ("W02", "command_file:2:GITHUB_OUTPUT"): edit(2, "launch_end", command_files_copied={}),
            ("W10", "launch_outcome:2"): lambda recs: recs.remove(next(r for r in recs if r["kind"] == "launch_cancel")),
            ("W02", "unexpected_launch:6"): lambda recs: recs.insert(-6, {"kind": "launch_start", "index": 6,
                                                                          "launch_kind": "shell"}),
            ("W02", "teardown_unverified"): lambda recs: recs[-1].update(teardown_verified=False),
            ("W02", "job_result_mismatch"): lambda recs: next(r for r in recs if r["kind"] == "worker_result").update(
                result="failure"),
            ("W02", "workspace:composite-copy.txt"): lambda recs: next(
                r for r in recs if r["kind"] == "workspace")["files"].pop("composite-copy.txt"),
            ("W10", "workspace_present:unexpected"): lambda recs: next(
                r for r in recs if r["kind"] == "workspace")["files"].update(unexpected={"size": 1, "sha256": "x"}),
            ("W02", "gateway_missing:git:upload-pack"): lambda recs: drop_decision(recs, "git:upload-pack"),
            ("W04", "gateway_forbidden:denied:token_invalid"): lambda recs: next(
                r for r in recs if r["kind"] == "gateway")["decisions"].append({"decision": "denied:token_invalid"}),
            ("W06", "legacy_protocol:cache_v1"): lambda recs: next(
                r for r in recs if r["kind"] == "gateway")["decisions"].append({"decision": "legacy:cache_v1"}),
            ("W04", "service_state"): lambda recs: next(
                r for r in recs if r["kind"] == "service_state")["summary"].update(artifacts=[]),
            ("W02", "launch_refused:template_mismatch"): lambda recs: recs.insert(0, {
                "kind": "launch_refused", "reason": "template_mismatch"}),
            ("W02", "request_conflict:abc"): lambda recs: recs.insert(0, {"kind": "launch_conflict", "request_id": "abc"}),
        }
        for (case_id, reason), mutate in controls.items():
            with self.subTest(case=case_id, reason=reason):
                result = self.run_case(case_id, mutate)
                self.assertIn(reason, result["reasons"])
                self.assertFalse(result["as_expected"] and CASES["cases"][case_id]["expected"]["verdict"] == "pass")

    def find(self, recs, kind, index=None):
        return next(i for i, r in enumerate(recs) if r["kind"] == kind and (index is None or r.get("index") == index))

    def test_parent_reproduced_record_attacks_are_rejected(self):
        """Inserted prior conflicting launch_end, an end before its start, a duplicate terminal end."""
        def prior_conflict(recs):
            recs.insert(self.find(recs, "launch_start", 4), {"kind": "launch_end", "index": 4, "outcome": "exited",
                                                             "code": 74, "pid": 1004, "request_id": "req-4"})
        result = self.run_case("W02", prior_conflict)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("launch_record_order:4", result["reasons"])

        def end_before_start(recs):
            end = recs.pop(self.find(recs, "launch_end", 2))
            recs.insert(self.find(recs, "launch_start", 2), end)
        result = self.run_case("W02", end_before_start)
        self.assertIn("launch_record_order:2", result["reasons"])

        def duplicate_end(recs):
            recs.insert(self.find(recs, "launch_end", 3) + 1, dict(recs[self.find(recs, "launch_end", 3)]))
        result = self.run_case("W02", duplicate_end)
        self.assertIn("launch_record_duplicate:3:launch_end", result["reasons"])

        def double_terminal(recs):
            recs.insert(len(recs) - 1, {"kind": "end", "teardown_verified": True})
        result = self.run_case("W02", double_terminal)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("teardown_unverified", result["reasons"])

    def test_launch_chain_needs_positive_evidence(self):
        def edit(kind, index, **fields):
            return lambda recs: recs[self.find(recs, kind, index)].update(fields)

        def drop(kind, index):
            return lambda recs: recs.pop(self.find(recs, kind, index))
        controls = {
            "launch_exec_unproved:2": edit("launch_exec", 2, exe_match=False),
            "launch_exec_unproved:3": edit("launch_exec", 3, argv=["/usr/bin/bash", "-c", "x"]),
            "launch_pid_mismatch:1": edit("launch_wait", 1, pid=4242),
            "launch_wait_mismatch:2": edit("launch_wait", 2, code=9),
            "launch_cleanup_unverified:2": edit("launch_cleanup", 2, samples=0),
            "launch_cleanup_unverified:3": edit("launch_cleanup", 3, sampled_max={"job": None, "steps": 1}),
            "launch_cleanup_unverified:4": edit("launch_cleanup", 4, read_errors=1),
            "launch_effects_withheld:2": edit("launch_end", 2, effects_withheld="drain did not finish"),
            "launch_record_missing:2:launch_exec": drop("launch_exec", 2),
            "launch_record_missing:3:launch_cleanup": drop("launch_cleanup", 3),
            "launch_request_mismatch:2": edit("launch_end", 2, request_id="other"),
            "launch_stage:5": edit("launch_start", 5, stage="main"),
            "launch_entry_path:1": edit("launch_start", 1, entry_path="/work/_actions/x/other.js"),
            "replay_mismatch:2": lambda recs: recs.insert(-3, {"kind": "launch_replay", "index": 2,
                                                               "request_id": "req-2", "digest": "changed"}),
            "binding_missing": lambda recs: recs.pop(0),
            "binding_mismatch": edit("case_bind", None, revision="other"),
            "worker_claim_unbound": lambda recs: recs[self.find(recs, "worker_result")].update(worker_exit=102),
            "gateway_decisions_incomplete": lambda recs: recs[self.find(recs, "gateway")]["decisions"].pop(0),
            "workspace_unobserved": edit("workspace", None, complete=False),
            "guest_teardown_unverified": edit("teardown", None, worker_pids_current=None),
        }
        for reason, mutate in controls.items():
            with self.subTest(reason=reason):
                result = self.run_case("W02", mutate)
                self.assertIn(reason, result["reasons"])
                self.assertEqual(result["verdict"], "rejected")
        identical = self.run_case("W02", lambda recs: recs.insert(-3, {"kind": "launch_replay", "index": 2,
                                                                       "request_id": "req-2", "digest": "d2"}))
        self.assertTrue(identical["as_expected"], identical)
        other = ideal_compiled(CASES["cases"]["W02"])
        other["job_sha256"] = "f" * 64
        self.assertIn("binding_mismatch", self.run_case("W02", compiled=other)["reasons"])

    def test_worker_exec_wait_and_frames_are_bound(self):
        def edit(kind, **fields):
            def apply(recs):
                record = next(r for r in recs if r["kind"] == kind)
                record.update(fields)
                return recs
            return apply
        controls = {
            ("W02", "worker_exec_unproved"): edit("worker_exec", exe_match=False),
            ("W02", "worker_exec_unproved", 2): edit("worker_exec", argv=["/usr/bin/bash"]),
            ("W02", "worker_wait_mismatch"): edit("worker_wait", exit=102),
            ("W02", "worker_wait_mismatch", 2): edit("worker_wait", pid=901),
            ("W10", "worker_frames_mismatch"): edit("worker_wait", frames=[{"type": 1}]),
            ("W02", "worker_frames_mismatch"): edit("worker_wait", frames=[{"type": 1}, {"type": 2}]),
        }
        for key, mutate in controls.items():
            case = dict(CASES["cases"][key[0]], id=key[0])
            with self.subTest(control=key):
                recs = mutate(ideal_records(case))
                verdict = wvalidate.validate(case, recs, [], ideal_host(case), ideal_compiled(case),
                                             ideal_reservation(case), RUN_ID)
                self.assertIn(key[1], verdict["reasons"])
                self.assertNotEqual(verdict["verdict"], "pass")

    def test_host_facts_override_guest_claims(self):
        controls = {
            "host_record_missing": lambda h: h.clear(),
            "host_error:qemu exited 1": lambda h: h["errors"].append("qemu exited 1"),
            "budget_exceeded:setup": lambda h: h["seconds"].update(setup=121),
            "budget_exceeded:cleanup": lambda h: h["seconds"].update(cleanup=61),
            "budget_unmeasured:job": lambda h: h["seconds"].pop("job"),
            "budget_exceeded:watchdog": lambda h: h.update(watchdog_fired=True),
            "host_teardown_unverified": lambda h: h["teardown"].update(scope_absent=None),
            "host_binding_mismatch": lambda h: h.update(run_id="1" * 32),
        }
        for reason, mutate in controls.items():
            for case_id in ("W02", "W01"):
                with self.subTest(reason=reason, case=case_id):
                    if case_id == "W01" and reason == "budget_unmeasured:job":
                        continue
                    result = self.run_case(case_id, host_mutate=mutate)
                    self.assertIn(reason, result["reasons"])
                    self.assertFalse(result["as_expected"])

    def test_w01_needs_the_exact_paused_refusal(self):
        self.assertTrue(self.run_case("W01")["as_expected"])
        controls = {
            "paused_refusal_mismatch": lambda h: h["paused_refusal"]["mismatch"].update(memory_max={
                "expected": "1", "observed": "2"}),
            "paused_refusal_mismatch ": lambda h: h["paused_refusal"]["mismatch"]["pids_max"].update(observed="256"),
            "paused_refusal_unproved": lambda h: h["paused_refusal"].update(cont_sent=True),
            "paused_refusal_unproved ": lambda h: h["paused_refusal"].update(launcher_exit=1),
            "paused_refusal_unproved  ": lambda h: h["paused_refusal"].update(status="running"),
            "serial_unmeasured:console": lambda h: h["serial_bytes"].update(console=None),
            "serial_bytes:channel": lambda h: h["serial_bytes"].update(channel=1),
        }
        for reason, mutate in controls.items():
            with self.subTest(reason=reason):
                result = self.run_case("W01", host_mutate=mutate)
                self.assertIn(reason.strip(), result["reasons"])
                self.assertEqual(result["verdict"], "rejected")
        # Channel problems on a withheld case are a start, never a not_started.
        result = self.run_case("W01", extra_bytes=b"GPC1 junk\n")
        self.assertIn("started", result["reasons"])
        self.assertEqual(result["verdict"], "rejected")

    def test_bad_key_and_started_withheld_case(self):
        result = self.run_case("W02", key=b"z" * 32)
        self.assertTrue(any(r.startswith("channel:bad_hmac") for r in result["reasons"]))
        result = self.run_case("W01", host_mutate=lambda h: h["serial_bytes"].update(console=10))
        self.assertIn("serial_bytes:console", result["reasons"])
        self.assertFalse(result["as_expected"])


# ---------------------------------------------------------------------------
WENTER_DIRS = []
atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in WENTER_DIRS])


@unittest.skipUnless(wjail.abi_version() >= 1, "Landlock not available on this kernel")
def build_wenter():
    """Compile gp-wenter into scratch, removed at exit; None when no C compiler is available."""
    if not shutil.which("gcc"):
        return None
    WENTER_DIRS.append(scratch())
    out = WENTER_DIRS[-1] + "/gp-wenter"
    source = os.path.join(HERE, "gp-wenter.c")
    for extra in (["-static"], []):
        done = subprocess.run(["gcc", *extra, "-O2", "-Wall", "-Wextra", "-Werror", "-o", out, source],
                              capture_output=True, timeout=120)
        if done.returncode == 0:
            return out
    raise AssertionError(done.stderr.decode(errors="replace")[-2000:])


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


class FakeCgroups:
    """CgroupOps without cgroupfs: a group holds the attached pid and any pid written to leftover_file."""

    def __init__(self, root, leftover_file):
        self.root, self.leftover_file = root, leftover_file
        self.groups, self.kills, self.signals = {}, [], []
        self.unreadable = False

    def create(self, name):
        path = f"{self.root}/cg-{name}"
        os.mkdir(path)
        self.groups[path] = {"pids": set(), "removed": False}
        return path

    def attach(self, path, pid):
        self.groups[path]["pids"].add(pid)

    def procs(self, path):
        pids = set(self.groups[path]["pids"])
        try:
            with open(self.leftover_file) as handle:
                pids |= {int(p) for p in handle.read().split()}
        except OSError:
            pass
        return sorted(p for p in pids if alive(p))

    def signal(self, path, sig):
        self.signals.append(int(sig))
        for pid in self.procs(path):
            os.kill(pid, sig)

    def kill(self, path):
        self.kills.append(path)
        self.signal(path, signal.SIGKILL)

    def populated(self, path):
        return bool(self.procs(path))

    def remove(self, path):
        os.rmdir(path)
        self.groups[path]["removed"] = True
        return True

    def sample(self):
        count = sum(len(self.procs(p)) for p, g in self.groups.items() if not g["removed"])
        return {"job": None if self.unreadable else count, "steps": count}


class ExecutorTests(unittest.TestCase):
    """gp-wlaunch -> LaunchServer -> ConfinedExecutor -> gp-wenter landlock-exec -> /usr/bin/bash.

    Real processes, unprivileged: the cgroups are FakeCgroups and the
    workload sees the Worker's own temp files (wtree=""), because the test
    has no mount namespace. Everything else is the production path: exec
    proof by inode, the supervisor's waitpid, cancel and timeout signalling,
    cleanup before effects, separate stdout/stderr streams.
    """

    @classmethod
    def setUpClass(cls):
        cls.wenter = build_wenter()

    def setUp(self):
        if self.wenter is None:
            self.skipTest("gcc not available to build gp-wenter")
        self.t = Tree()
        self.leftover = self.t.root + "/leftover.pid"
        self.cg = FakeCgroups(self.t.root, self.leftover)
        self.expected = "/usr/bin/bash"
        self.h = None

    def tearDown(self):
        if self.h:
            self.h.stop()
            self.assertTrue(self.h.assert_stopped)
        try:
            with open(self.leftover) as handle:
                for pid in handle.read().split():
                    if alive(int(pid)):
                        os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass
        self.t.cleanup()

    def harness(self, grace=10, **kw):
        def make(emit):
            return wexec.ConfinedExecutor(
                self.t.layout, self.t.root, emit, self.cg,
                enter_argv=lambda plan, cg: [self.wenter, "--traceme", "landlock-exec", "--allow", "/", "--",
                                             *plan["workload_argv"]],
                expected_exe=lambda plan: self.expected, uid=None, gid=None, cancel_grace=grace, wtree="")
        self.h = ServerHarness(self.t, executor=make, **kw)
        self.t.layout.bash_shim = self.h.client_dir + "/bash"
        self.t.layout.node = self.h.client_dir + "/node"
        return self.h

    def chain(self, index=1):
        with self.h.lock:
            return [r for r in self.h.records if r.get("index") == index and r["kind"] in wvalidate.LAUNCH_KINDS]

    def wait_for_end(self, seconds=20):
        deadline = time.monotonic() + seconds
        while "launch_end" not in self.h.kinds() and time.monotonic() < deadline:
            time.sleep(0.05)

    def test_streams_exit_status_and_positive_launch_chain(self):
        h = self.harness()
        out_file = self.t.temp + "/_runner_file_commands/set_output_x"
        path, _ = self.t.script('echo out\necho err >&2\necho "k=v" >> "$GITHUB_OUTPUT"\nexit 4\n')
        code, out, err = h.run_client("bash", ["-e", path], env={"PATH": "/usr/bin", "GITHUB_OUTPUT": out_file})
        self.assertEqual((code, out), (4, b"out\n"), err)
        self.assertIn(b"err\n", err)
        chain = self.chain()
        self.assertEqual([r["kind"] for r in chain], list(wvalidate.LAUNCH_KINDS))
        start, exe, wait, clean, end = chain
        self.assertEqual((exe["exe_match"], exe["argv"]), (True, start["workload_argv"]))
        self.assertEqual((wait["pid"], end["pid"]), (exe["pid"], exe["pid"]))
        self.assertEqual((wait["outcome"], wait["code"], end["effects_withheld"]), ("exited", 4, None))
        self.assertTrue(clean["verified"] and clean["samples"] >= 1 and clean["read_errors"] == 0, clean)
        self.assertEqual(end["command_files_copied"]["GITHUB_OUTPUT"]["sha256"],
                         hashlib.sha256(b"k=v\n").hexdigest())
        self.assertNotIn("env", start)
        reasons = []
        wvalidate.launch_groups(chain, reasons)
        self.assertEqual(reasons, [])

    def test_leftover_process_is_killed_before_effects(self):
        h = self.harness()
        path, _ = self.t.script(f"sleep 60 &\necho $! > {self.leftover}\nexit 0\n")
        code, _, err = h.run_client("bash", ["-e", path])
        self.assertEqual(code, 0, err)
        _, _, _, clean, end = self.chain()
        self.assertEqual((clean["leftover"], clean["verified"], end["effects_withheld"]), (1, True, None))
        self.assertTrue(self.cg.kills)
        with open(self.leftover) as handle:
            self.assertFalse(alive(int(handle.read())))

    def test_client_cancel_signals_the_step(self):
        h = self.harness()
        path, _ = self.t.script("trap 'exit 9' INT\necho ready\nwhile :; do sleep 0.05; done\n")
        process = h.run_client("bash", ["-e", path], wait=False)
        self.assertEqual(process.stdout.readline(), b"ready\n")
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=CLIENT_SECONDS)
        self.wait_for_end()
        _, _, wait, clean, end = self.chain()
        self.assertEqual((wait["outcome"], wait["code"], wait["initiated"]), ("exited", 9, "cancel"))
        self.assertIn(int(signal.SIGINT), self.cg.signals)
        self.assertTrue(clean["verified"])

    def test_timeout_terminates_then_kills(self):
        h = self.harness(grace=1, step_seconds=1)
        path, _ = self.t.script("trap '' TERM\nwhile :; do sleep 0.05; done\n")
        code, _, _ = h.run_client("bash", ["-e", path])
        _, _, wait, clean, end = self.chain()
        self.assertEqual((wait["outcome"], wait["signal"], wait["initiated"]),
                         ("signaled", int(signal.SIGKILL), "timeout"))
        self.assertEqual(self.cg.signals[:2], [int(signal.SIGTERM), int(signal.SIGKILL)])
        self.assertTrue(clean["verified"])
        self.assertNotEqual(code, 0)

    def test_unexpected_executable_fails_and_withholds_effects(self):
        h = self.harness()
        self.expected = "/usr/bin/true"
        out_file = self.t.temp + "/_runner_file_commands/set_output_y"
        path, _ = self.t.script('echo "k=v" >> "$GITHUB_OUTPUT"\n')
        code, out, _ = h.run_client("bash", ["-e", path], env={"PATH": "/usr/bin", "GITHUB_OUTPUT": out_file})
        self.assertNotEqual(code, 0)
        self.assertEqual(out, b"")
        _, exe, wait, clean, end = self.chain()
        self.assertEqual((exe["exe_match"], wait["outcome"]), (False, "launch_failed"))
        self.assertEqual(end["effects_withheld"], "exec_unverified")
        self.assertNotIn("command_files_copied", end)
        self.assertTrue(clean["verified"])
        reasons = []
        wvalidate.launch_groups(self.chain(), reasons)
        self.assertIn("launch_exec_unproved:1", reasons)
        self.assertIn("launch_effects_withheld:1", reasons)

    def test_unreadable_counters_are_read_errors_not_zero(self):
        h = self.harness()
        self.cg.unreadable = True
        path, _ = self.t.script("sleep 0.3\n")
        code, _, err = h.run_client("bash", ["-e", path])
        self.assertEqual(code, 0, err)
        clean = self.chain()[3]
        self.assertGreater(clean["read_errors"], 0)
        self.assertNotIn("job", clean["sampled_max"])
        reasons = []
        wvalidate.launch_groups(self.chain(), reasons)
        self.assertIn("launch_cleanup_unverified:1", reasons)


class StageTests(unittest.TestCase):
    """ConfinedExecutor.stage with a separate workload tree."""

    def setUp(self):
        self.t = Tree()
        self.wtree = self.t.root + "/job/wtree"
        os.makedirs(self.wtree)
        self.ex = wexec.ConfinedExecutor(self.t.layout, self.t.root + "/job", None, None, None, None,
                                         uid=None, gid=None)

    def tearDown(self):
        self.t.cleanup()

    def plan(self, path, digest, files=None):
        return {"kind": "shell", "script_path": path, "script_sha256": digest, "command_files": files or {}}

    def test_script_is_copied_and_rehashed(self):
        path, digest = self.t.script("echo hi\n")
        files = {"GITHUB_ENV": self.t.temp + "/_runner_file_commands/set_env_1"}
        self.ex.stage(self.plan(path, digest, files))
        with open(self.wtree + path, "rb") as handle:
            self.assertEqual(handle.read(), b"echo hi\n")
        self.assertEqual(os.path.getsize(self.wtree + files["GITHUB_ENV"]), 0)

    def test_changed_or_planted_scripts_are_refused(self):
        path, _ = self.t.script("echo hi\n")
        with self.assertRaises(Refused) as caught:
            self.ex.stage(self.plan(path, "0" * 64))
        self.assertEqual(caught.exception.reason, "script_changed")
        path, digest = self.t.script("echo two\n")
        os.makedirs(os.path.dirname(self.wtree + path), exist_ok=True)
        os.symlink("/etc/passwd", self.wtree + path)
        with self.assertRaises(FileExistsError):
            self.ex.stage(self.plan(path, digest))


class FakeDouble:
    """The double's HTTP surface for the supervisor tests: 200 and an empty JSON object for every call."""

    def __init__(self):
        import http.server

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeWorker:
    def __init__(self):
        self.pid, self.sent = 4242, []

    def send(self, kind, body):
        data = wdomain.frame(kind, body)
        self.sent.append({"type": kind, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})

    def close_input(self):
        pass


class FakeOps:
    """Supervisor operations without privilege: real gateway listeners on loopback, a scripted executor."""

    def __init__(self, tree, conclusion="Succeeded", worker_exit=100, fail=None):
        self.t, self.conclusion, self.worker_exit, self.fail = tree, conclusion, worker_exit, fail
        self.calls, self.ports = [], {}
        self.state = tree.root + "/double"
        os.makedirs(self.state + "/blobs", exist_ok=True)
        with open(self.state + "/state.json", "w") as handle:
            json.dump({"artifacts": [], "caches": [{"key": "k1", "version": "v", "finalized": True}]}, handle)
        self.double = None

    def __getattr__(self, name):
        if name in ("private_seed", "prepare_job_disk", "stop_double"):
            return lambda *a: self.calls.append(name)
        raise AttributeError(name)

    def unmount_seed(self):
        return True

    def make_cgroups(self, budget):
        return {"job": "job", "worker": "worker", "steps": "steps"}

    def make_netns(self):
        return {"worker": "ns-worker", "job": "ns-job"}

    def install_runner(self, settings):
        self.settings = settings

    def start_double(self, port, service_import):
        self.double = FakeDouble()
        return self.double.port

    def double_state_dir(self):
        return self.state

    def listen(self, netns, port):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        self.ports[netns] = sock.getsockname()[1]
        return sock

    def layout(self):
        return self.t.layout

    def executor(self, emit, layout, cgroups, netns, budget):
        return ScriptedExecutor()

    def launch_socket(self):
        return self.t.root + "/wlaunch.sock"

    def shim_state_dir(self):
        return self.t.root + "/shim-state"

    def write_shim(self, config, fault):
        self.shim = (config, fault)

    def job_message(self):
        return "{}"

    def spawn_worker(self, cgroups, netns):
        if self.fail == "exec":
            return FakeWorker(), {"pid": 4242, "exe_match": False, "label": "exec_unverified"}
        argv = ["/gpw/runner/bin/Runner.Worker", "spawnclient", "7", "8"]
        return FakeWorker(), {"pid": 4242, "exe_match": True, "label": "ok", "argv": argv, "expected_argv": argv}

    def wait_worker(self, worker, deadline, grace):
        import http.client
        if self.fail == "worker":
            raise OSError("worker wait failed")
        conn = http.client.HTTPConnection("127.0.0.1", self.ports["ns-worker"], timeout=10)
        conn.request("POST", "/run/completejob", body=json.dumps({"conclusion": self.conclusion}),
                     headers={"content-type": "application/json"})
        self.completejob = conn.getresponse().status
        conn.close()
        return self.worker_exit, None

    def workspace_manifest(self):
        return {}, True

    def service_summary(self):
        return wdomain.service_summary(self.state)

    def service_export(self):
        return b"export"

    def kill_all(self, deadline):
        self.calls.append("kill_all")

    def teardown_facts(self):
        return {"job_pids_current": "0", "worker_pids_current": "0", "populated": []}


def supervisor_plan(case_id, **extra):
    case = CASES["cases"][case_id]
    plan = {"case": case_id, "run_id": RUN_ID, "authorization": CASES["authorization"], "revision": "rev",
            "budget": wbudget.effective(), "compiled": ideal_compiled(case), "git_repos": [],
            "worker_origin": "http://127.0.0.1:8081/", "workload_origin": "http://actions.localhost:8080/",
            "pins": {}}
    plan.update(extra)
    return plan


class SupervisorTests(unittest.TestCase):
    """wsupervisor.Supervisor with fake privileged operations; gateway HTTP and records are real."""

    def setUp(self):
        self.t = Tree()
        self.records = []

    def tearDown(self):
        if getattr(self, "ops", None) and self.ops.double:
            self.ops.double.close()
        self.t.cleanup()

    def run_supervisor(self, case_id="W02", clock=time.monotonic, **kw):
        self.ops = FakeOps(self.t, **kw)
        plan = supervisor_plan(case_id, export_service_state=True)
        sup = wsupervisor.Supervisor(self.ops, plan, KEY, KEY, lambda kind, **f: self.records.append(dict(f, kind=kind)),
                                     clock=clock)
        return sup.run(), sup

    def kinds(self):
        return [r["kind"] for r in self.records]

    def test_record_contract_around_the_launches(self):
        code, _ = self.run_supervisor()
        self.assertEqual(code, 0, self.records)
        kinds = self.kinds()
        self.assertEqual((kinds[0], kinds[-1]), ("case_bind", "end"))
        for kind in ("worker_exec", "worker_wait", "workspace", "gateway", "service_state", "service_export",
                     "worker_result", "teardown"):
            self.assertEqual(kinds.count(kind), 1, kind)
        self.assertLess(kinds.index("worker_result"), kinds.index("teardown"))
        self.assertEqual(self.ops.completejob, 200)
        self.assertEqual(self.ops.settings["serverUrl"], "http://127.0.0.1:8081")
        wait = next(r for r in self.records if r["kind"] == "worker_wait")
        self.assertEqual([f["type"] for f in wait["frames"]], [wdomain.MESSAGE_JOB])
        case = CASES["cases"]["W02"]
        verdict = wvalidate.validate(case, self.records, [], ideal_host(case), ideal_compiled(case),
                                     ideal_reservation(case), RUN_ID)
        contract = {r for r in verdict["reasons"] if not r.startswith(("missing_launch", "workspace:",
                                                                       "gateway_missing", "command_file"))}
        self.assertEqual(contract, set(), verdict["reasons"])

    def test_worker_claim_is_bound_to_completejob_and_exit(self):
        self.run_supervisor(conclusion="Failed", worker_exit=100)
        case = CASES["cases"]["W02"]
        verdict = wvalidate.validate(case, self.records, [], ideal_host(case), ideal_compiled(case),
                                     ideal_reservation(case), RUN_ID)
        self.assertIn("worker_claim_unbound", verdict["reasons"])

    def test_failures_still_tear_down_and_block_success(self):
        for fail in ("exec", "worker"):
            with self.subTest(fail=fail):
                self.records = []
                if getattr(self, "ops", None) and self.ops.double:
                    self.ops.double.close()
                code, _ = self.run_supervisor(fail=fail)
                self.assertEqual(code, 1)
                kinds = self.kinds()
                self.assertIn("supervisor_error", kinds)
                self.assertNotIn("worker_result", kinds)
                self.assertIn("kill_all", self.ops.calls)
                self.assertEqual(kinds[-2:], ["teardown", "end"])
                self.assertFalse(self.records[-1]["teardown_verified"])

    def test_setup_over_budget_runs_no_worker(self):
        now = [0.0]

        def clock():
            now[0] += 100.0
            return now[0]
        code, sup = self.run_supervisor(clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("budget_exceeded:setup", sup.errors)
        self.assertNotIn("worker_exec", self.kinds())
        self.assertEqual(self.kinds()[-1], "end")

    def test_records_are_signed_and_verifiable(self):
        out = bytearray()
        rec = wsupervisor.Recorder(KEY, RUN_ID, out.extend)
        rec.emit("case_bind", case="W02")
        rec.emit("end", teardown_verified=True)
        verified, problems = records.verify(bytes(out), KEY, RUN_ID)
        self.assertEqual(problems, [])
        self.assertEqual([r["kind"] for r in verified], ["case_bind", "end"])
        self.assertEqual(verified[-1]["records"], 2)


class DomainTests(unittest.TestCase):
    def test_spawn_frames_match_process_channel(self):
        data = wdomain.frame(wdomain.MESSAGE_JOB, '{"a":"é"}') + wdomain.frame(wdomain.MESSAGE_CANCEL, "")
        self.assertEqual(data[:8], (1).to_bytes(4, "little") + (18).to_bytes(4, "little"))
        self.assertEqual(wdomain.parse_frames(data), [(1, '{"a":"é"}'), (2, "")])
        with self.assertRaises(ValueError):
            wdomain.parse_frames(data[:-1])

    def test_enter_argv_and_allowlist(self):
        allow = wdomain.worker_allowlist("/gpw/runner", "/run/gp-wshim", ["/usr/lib/ld-linux-x86-64.so.2", None])
        self.assertEqual(allow, ["/gpw/runner/bin", "/gpw/runner/externals/node24/bin", "/run/gp-wshim",
                                 "/usr/lib/ld-linux-x86-64.so.2"])
        argv = wdomain.worker_enter_argv("/run/gp-wsup/gp-wenter", "/sys/fs/cgroup/gpworker", 9, "/run/gp-wshim",
                                         "/gpw/runner", "/run/gp-wsup/hosts", "/job/workspace",
                                         "/gpw/runner/_work/r/r", 1001, 1001, allow)
        self.assertEqual(argv[-4:], ["/gpw/runner/bin/Runner.Worker", "spawnclient", "7", "8"])
        self.assertEqual(argv[1:3], ["--traceme", "worker"])
        self.assertNotIn("/usr/bin/bash", argv)
        plan = {"cwd": "/gpw/runner/_work/r/r", "workload_argv": ["/usr/bin/bash", "-e", "/x.sh"]}
        step = wdomain.step_enter_argv("/w", "/cg", 9, "/job", "/gpw/runner", "/gpw/runner/_work",
                                       "/gpw/runner/_work/_temp", "/gpw/runner/_work/r/r", plan)
        self.assertEqual(step[step.index("--") + 1:], plan["workload_argv"])
        self.assertIn("actions.localhost", wdomain.HOSTS_TEXT)

    def test_gp_wenter_worker_dry_run_plan(self):
        wenter = build_wenter()
        if wenter is None:
            self.skipTest("gcc not available")
        argv = wdomain.worker_enter_argv(wenter, "/sys/fs/cgroup/gpworker", 9, "/run/gp-wshim", "/gpw/runner",
                                         "/run/gp-wsup/hosts", "/job/workspace", "/gpw/runner/_work/r/r", 1001,
                                         1001, ["/gpw/runner/bin"])
        argv.remove("--traceme")
        argv.insert(1, "--dry-run")
        done = subprocess.run(argv, capture_output=True, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        text = done.stdout.decode()
        for needle in ("/run/gp-wshim", "/gpw/runner/externals/node24/bin", "/etc/hosts", "creds 1001 1001"):
            self.assertIn(needle, text)

    def test_workspace_manifest_lists_links_without_following(self):
        root = scratch()
        try:
            with open(root + "/a.txt", "w") as handle:
                handle.write("hi\n")
            os.symlink("/etc/passwd", root + "/link")
            os.makedirs(root + "/.git")
            with open(root + "/.git/HEAD", "w") as handle:
                handle.write("x")
            files, complete = wdomain.workspace_manifest(root)
            self.assertTrue(complete)
            self.assertEqual(files, {"a.txt": {"size": 3, "sha256": hashlib.sha256(b"hi\n").hexdigest()},
                                     "link": {"type": "link"}})
            self.assertFalse(wdomain.workspace_manifest(root, limit=1)[1])
        finally:
            shutil.rmtree(root)

    def test_service_summary_reads_zip_members(self):
        import zipfile
        root = scratch()
        try:
            os.makedirs(root + "/blobs")
            with zipfile.ZipFile(root + "/blobs/artifact-1", "w") as archive:
                archive.writestr("color", "green\n")
            with open(root + "/state.json", "w") as handle:
                json.dump({"artifacts": [{"id": "1", "name": "green", "finalized": True},
                                         {"id": "2", "name": "red", "finalized": False}],
                           "caches": [{"key": "m0-cache-probe-a", "finalized": True}]}, handle)
            summary = wdomain.service_summary(root)
            self.assertEqual(summary["artifacts"][0]["zip_members"]["color"]["size"], 6)
            self.assertNotIn("zip_members", summary["artifacts"][1])
            self.assertTrue(wvalidate._state_matches(CASES["cases"]["W04"]["expected"]["service_state_after"],
                                                     {"artifacts": summary["artifacts"][:1], "caches": []}))
        finally:
            shutil.rmtree(root)

    def test_http_listener_refuses_chunked_and_oversize_bodies_before_the_gateway(self):
        import http.client
        seen = []

        class Gate:
            def handle(self, listener, method, target, headers, body):
                seen.append((listener, method, target, body))
                return 200, {"x-decision": "allowed", "content-length": "999"}, b"ok"
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        port = sock.getsockname()[1]
        server = wdomain.serve(Gate(), "workload", sock)
        try:
            def ask(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    response = conn.getresponse()
                    return response.status, response.getheader("x-decision"), response.read()
                finally:
                    conn.close()
            self.assertEqual(ask("POST", "/twirp/x", b"{}"), (200, "allowed", b"ok"))
            self.assertEqual(ask("POST", "/twirp/x", iter([b"{}"]), {"transfer-encoding": "chunked"})[0], 411)
            self.assertEqual(ask("PUT", "/blob", None, {"content-length": str(wdomain.REQUEST_BODY_MAX + 1)})[0],
                             413)
            self.assertEqual(seen, [("workload", "POST", "/twirp/x", b"{}")])
        finally:
            server.shutdown()
            server.server_close()

    def test_w10_cancel_frame_follows_the_named_launch(self):
        class Server:
            def __init__(self):
                self.calls = 0

            def launch_started_at(self, index):
                self.calls += 1
                return 10.0 if index == 2 and self.calls >= 3 else None

        class Worker:
            sent = []

            def send(self, kind, body):
                self.sent.append((kind, body, now[0]))
        now = [10.0]

        def clock():
            return now[0]
        emitted = []
        sup = wsupervisor.Supervisor(None, supervisor_plan("W10"), KEY, KEY,
                                     lambda kind, **f: emitted.append(dict(f, kind=kind)), clock=clock)
        sup.server, sup.worker = Server(), Worker()
        sup.cancel_after({"after_launch": 2, "delay_seconds": 0}, deadline=11.0)
        self.assertEqual([(k, b) for k, b, _ in Worker.sent], [(wdomain.MESSAGE_CANCEL, "")])
        self.assertEqual(emitted, [{"kind": "worker_cancel_sent", "after_launch": 2, "delay_seconds": 0}])
        Worker.sent.clear()
        sup.server = type("Never", (), {"launch_started_at": lambda self, i: None})()
        now[0] = 12.0
        sup.cancel_after({"after_launch": 2, "delay_seconds": 0}, deadline=11.0)
        self.assertEqual(Worker.sent, [], "no cancel after the job deadline")


STUB_QEMU = r"""
import os, shutil, sys, time
vm, source = sys.argv[1:3]
with open(vm + "/qemu.pid", "w") as handle:
    handle.write(str(os.getpid()))
state = "paused (prelaunch)"
out = sys.stdout
out.write("QEMU stub monitor\n(qemu) ")
out.flush()
for line in sys.stdin:
    command = line.strip()
    if command == "info status":
        out.write(f"{command}\nVM status: {state}\n(qemu) ")
    elif command == "cont":
        state = "running"
        out.write("cont\n(qemu) ")
        out.flush()
        if os.path.exists(source):
            shutil.copyfile(source, vm + "/channel.log")
        time.sleep(0.2)
        sys.exit(0)
    elif command == "quit":
        sys.exit(0)
    else:
        out.write(command + "\n(qemu) ")
    out.flush()
sys.exit(1)
"""


class StubHostOps:
    """whost operations with an HMP emulator instead of QEMU: no VM, no virsh, no systemd, no network."""

    def __init__(self, root):
        import host as confined
        self.h = confined
        self.root = root
        self.calls = []
        os.makedirs(root + "/VMs")
        self.iso_path = root + "/guest.iso"
        with open(self.iso_path, "wb") as handle:
            handle.write(b"iso")
        self.stub = root + "/stub-qemu.py"
        with open(self.stub, "w") as handle:
            handle.write(STUB_QEMU)
        self.cgroup_values = {"cpu.max": "200000 100000", "memory.max": "4294967296", "memory.swap.max": "0",
                              "pids.max": "512"}

    def check_environment(self):
        pass

    def no_guest_running(self):
        return True

    def iso(self):
        from pathlib import Path
        return Path(self.iso_path), wseed.sha256_file(self.iso_path)

    def vm_root(self):
        return self.root + "/VMs"

    def scratch(self):
        return tempfile.mkdtemp(prefix="gp-wi.", dir=self.root)

    def prepare_vm(self, vm, iso, seed):
        for name in ("seed.iso", "job.img", "console.log", "channel.log"):
            (vm / name).touch(mode=0o600, exist_ok=False)
        self.seed = seed
        return vm / "vmlinuz-linux", vm / "initramfs-linux.img"

    def define(self, name, vm, iso):
        self.calls.append(("define", name))

    def undefine(self, name):
        self.calls.append(("undefine", name))

    def vm_check(self, name):
        return {"exit": 0, "classes": ["dev"] * 3, "pass": True}

    def launch(self, scope, runtime, name, vm, kernel, initrd, iso):
        self.calls.append(("launch", scope))
        return subprocess.Popen([sys.executable, "-I", self.stub, str(vm), self.seed + "/channel.src"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def monitor(self, proc):
        return self.h.Monitor(proc)

    def gate_checks(self, record, vm, iso, scope, monitor, pid, expect):
        checks = record["checks"]
        for name in whost.confined_validate.GATE:
            checks.setdefault(name, {"pass": True})
        checks["host_cgroup"] = {"values": dict(self.cgroup_values), "pass": self.cgroup_values == expect}
        status = monitor.command("info status")
        checks["qemu_paused"] = {"pass": status is not None and "paused (prelaunch)" in status}
        checks["serial_before_permit"] = {"console": (vm / "console.log").stat().st_size,
                                          "channel": (vm / "channel.log").stat().st_size}

    def quit_paused(self, proc, monitor):
        self.calls.append(("quit",))
        return self.h.quit_paused(proc, monitor)

    def watchdog(self, deadline, vm, scope):
        dog = self.h.Watchdog(deadline, ((vm / "channel.log", self.h.CHANNEL_LIMIT),), lambda: None)
        dog.start()
        return dog

    def stop_launcher(self, proc, scope, monitor, steps):
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    def process_absent(self, pid, name):
        return not os.path.exists(f"/proc/{pid}")

    def scope_absent(self, scope):
        return True

    def domain_absent(self, name):
        return ("undefine", name) in self.calls

    def copy_serial(self, source, target, limit):
        return self.h.copy_serial(source, target, limit)

    def remove_owned(self, path):
        return self.h.remove_owned(path)

    def channel_limits(self):
        return self.h.CONSOLE_LIMIT, self.h.CHANNEL_LIMIT


class HostStubTests(unittest.TestCase):
    """whost.start end to end with a stub QEMU and a synthetic ledger; the approved-stub success path."""

    def setUp(self):
        self.root = scratch()
        self.ledger_dir = self.root + "/ledger"
        os.mkdir(self.ledger_dir)
        self.ops = StubHostOps(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def compile_fn(self, case_id, out_dir, key):
        return dict(ideal_compiled(CASES["cases"][case_id]), admitted=True)

    def seed_fn(self, case_id, seed, *args):
        if len(args) == 1:
            return {"inputs": {}}
        _, run_id, revision, run_key = args[:4]
        case = CASES["cases"][case_id]
        recs = ideal_records(case)
        recs[-1] = dict(recs[-1], seconds={"setup": 40.0, "job": 300.0})
        recs = self.mutate(recs)
        with open(seed + "/channel.src", "wb") as handle:
            handle.write(sign(recs, run_key, run_id))
        return {"inputs": {}}

    def mutate(self, recs):
        return recs

    def start(self, case_id):
        return whost.start(case_id, ops=self.ops, ledger_dir=self.ledger_dir, synthetic=True,
                           preflight_fn=lambda case, directory: {"ok": True, "revision": "rev"},
                           compile_fn=self.compile_fn, seed_fn=self.seed_fn, revision="rev")

    def ledger(self):
        return wledger.Ledger(self.ledger_dir, CASES, LIVE_LEDGER, synthetic=True)

    def test_withheld_then_approved_stub_success(self):
        self.ops.cgroup_values["pids.max"] = "512"
        first = self.start("W01")
        self.assertEqual((first["verdict"], first["as_expected"], first["teardown_verified"]),
                         ("not_started", True, True), first)
        self.assertIn(("quit",), self.ops.calls)
        second = self.start("W02")
        self.assertEqual((second["verdict"], second["as_expected"], second["teardown_verified"]),
                         ("pass", True, True), second)
        with self.ledger() as led:
            self.assertEqual(led.next_case(), "W03")
            outcome = led.outcome("W02")
            self.assertEqual((outcome["verdict"], outcome["stop"], outcome["host_cleanup"]), ("pass", False, True))
        with open(second["run_dir"] + "/host-record.json") as handle:
            record = json.load(handle)
        self.assertEqual((record["permit"], record["seconds"]["setup"], record["serial_bytes"]["console"]),
                         ("sent", 40.0, 0))
        self.assertEqual(os.listdir(self.root + "/VMs"), [])
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith("gp-wi.")], [])

    def test_forged_guest_records_stop_the_sequence(self):
        self.start("W01")
        self.mutate = lambda recs: [r for r in recs if r["kind"] != "launch_exec"]
        result = self.start("W02")
        self.assertEqual((result["verdict"], result["as_expected"]), ("rejected", False))
        with self.ledger() as led:
            self.assertTrue(led.outcome("W02")["stop"])
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.next_case()
            self.assertEqual(caught.exception.reason, "sequence_stopped")

    def test_w01_refusal_from_another_gate_is_not_the_expected_refusal(self):
        original = self.ops.gate_checks

        def gate(record, *args):
            original(record, *args)
            record["checks"]["host_parent_io"] = {"pass": False}
        self.ops.gate_checks = gate
        result = self.start("W01")
        self.assertFalse(result["as_expected"])
        self.assertTrue(any("unexpected gate result" in e for e in result["errors"]))

    def test_preflight_refusal_creates_nothing(self):
        result = whost.start("W01", ops=self.ops, ledger_dir=self.ledger_dir, synthetic=True,
                             preflight_fn=lambda case, directory: {"ok": False, "problems": ["launcher_missing"]})
        self.assertEqual(result["refused"], "preflight")
        self.assertEqual(os.listdir(self.ledger_dir), [])
        self.assertEqual(self.ops.calls, [])

    def test_live_ledger_cannot_be_used_from_a_test_seam(self):
        with self.assertRaises(wledger.LedgerRefused):
            whost.start("W01", ops=self.ops, ledger_dir=LIVE_LEDGER, synthetic=True,
                        preflight_fn=lambda case, directory: {"ok": True, "revision": "rev"})


class SeedTests(unittest.TestCase):
    """wseed's pure parts; the full build reads the pinned caches and is checked by hand (see README)."""

    def plan(self, case_id):
        case = dict(CASES["cases"][case_id], id=case_id)
        compiled = dict(ideal_compiled(case), readable_jobs=[], not_before=1, expires=2)
        return wseed.plan_document(case, CASES, RUN_ID, "0" * 40, compiled, wbudget.effective())

    def test_case_specific_plan_fields(self):
        self.assertEqual(self.plan("W10")["cancel"]["after_launch"], 2)
        self.assertEqual(self.plan("W11")["shim_fault"], 2)
        self.assertEqual(self.plan("W12")["fixture_env"]["script_sha256"][:8], "b14fe6a8")
        self.assertTrue(self.plan("W04")["export_service_state"])
        w02 = self.plan("W02")
        self.assertEqual((w02["cancel"], w02["shim_fault"], w02["fixture_env"]), (None, None, None))
        self.assertEqual(w02["budget"]["setup"], 120)
        self.assertEqual(set(w02["pins"].values()), {"checkout-v4.4.0:dist/index.js"})
        self.assertNotIn("fixture_token", json.dumps(w02))

    def test_copies_are_pinned_and_never_follow_links(self):
        root = scratch()
        try:
            with open(root + "/a", "w") as handle:
                handle.write("a")
            os.symlink(root + "/a", root + "/link")
            with self.assertRaises(wseed.SeedError):
                wseed.copy_checked(root + "/a", root + "/b", "0" * 64)
            with self.assertRaises(wseed.SeedError):
                wseed.copy_checked(root + "/link", root + "/c")
            self.assertEqual(wseed.copy_checked(root + "/a", root + "/d"), hashlib.sha256(b"a").hexdigest())
        finally:
            shutil.rmtree(root)


class LandlockTests(unittest.TestCase):
    def test_exec_allowlist(self):
        root = scratch()
        try:
            allowed = root + "/allowed"
            os.makedirs(allowed)
            shutil.copy("/usr/bin/true", allowed + "/true")
            loader = wjail.elf_interpreter("/usr/bin/true")
            paths = [allowed] + ([loader] if loader else [])
            read_r, read_w = os.pipe()
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(read_r)
                    wjail.restrict_exec(paths)
                    results = []
                    for target in (allowed + "/true", "/usr/bin/true"):
                        child = os.fork()
                        if child == 0:
                            try:
                                os.execv(target, [target])
                            except OSError as error:
                                os._exit(100 + error.errno)
                        _, status = os.waitpid(child, 0)
                        results.append(os.waitstatus_to_exitcode(status))
                    os.write(read_w, json.dumps(results).encode())
                finally:
                    os._exit(0)
            os.close(read_w)
            data = b""
            while True:
                chunk = os.read(read_r, 1024)
                if not chunk:
                    break
                data += chunk
            os.close(read_r)
            os.waitpid(pid, 0)
            import errno
            self.assertEqual(json.loads(data), [0, 100 + errno.EACCES])
        finally:
            shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main(verbosity=1)
