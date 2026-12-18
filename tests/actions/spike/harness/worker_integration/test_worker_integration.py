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
import tarfile
import tempfile
import threading
import time
import unittest
import uuid
from itertools import product
from urllib import parse as urllib_parse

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
import wgitcheck  # noqa: E402
import wtrial  # noqa: E402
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


# Transfer shapes and digests from the curated runner-sm-produce-green-a2 and runner-cache-1..3 double logs:
# @actions/artifact sends one Put Block and one Put Block List; actions/cache one plain Put Blob per entry.
ARTIFACT_BLOCK = {"bytes": 132, "sha256": "a4663ac5344990cae0cf5d83809f48eb9d240e1e14a78ad21b35b4f75577dc73"}
ARTIFACT_BLOCKLIST = {"bytes": 159, "sha256": "b5b13eab5c3ac20ebc58c0cbd8dd050c09a6f8995e5a6558d468b871d76fb356"}
CACHE_BLOBS = [{"bytes": 252, "sha256": "15c34244c9d047ea2b104017105880300cf69b13cd8420f91a4bce8520c946e8"},
               {"bytes": 269, "sha256": "1d721bdd8996ff47173c50829739e1c24377b7b37d8cb1a5b3eda92d74c3ef08"}]
IDEAL_VERSION = "9" * 64
IDEAL_IMPORT = "a" * 64
IDEAL_EXPORT = b"synthetic-export"
# The frame of the FakeOps job message "{}", so supervisor and validator tests share one binding.
IDEAL_JOB_FRAME = {"bytes": len(wdomain.frame(wdomain.MESSAGE_JOB, "{}")),
                   "sha256": hashlib.sha256(wdomain.frame(wdomain.MESSAGE_JOB, "{}")).hexdigest()}


def ideal_host(case):
    host = {"case": case["id"], "run_id": RUN_ID, "reservation": ideal_reservation(case), "errors": [],
            "seconds": {"setup": 50.0, "job": 100.0, "cleanup": 10.0, "total": 200.0}, "watchdog_fired": False,
            "teardown": {"scope_absent": True, "process_absent": True, "domain_absent": True, "owned_removed": True},
            "permit": "sent", "permit_ack": True, "launcher_exit": 0,
            "serial_bytes": {"console": 1000, "channel": 2000}, "serial_complete": {"console": True, "channel": True},
            "job_frame": dict(IDEAL_JOB_FRAME),
            "checks": {name: {"pass": True} for name in ("vm_check", "qemu_binary", "qemu_devices",
                                                          "vm_state_location", "qemu_paused")}}
    host["checks"].update(
        host_cgroup={"values": dict(wvalidate.HOST_ACTUAL), "in_t3build_slice": True, "pass": True},
        host_parent_io={"limits": {"rbps": "100000000", "wbps": "50000000"}, "pass": True},
        serial_before_permit={"console": 0, "channel": 0})
    if case.get("imports_service_state"):
        host["service_import_sha256"] = IDEAL_IMPORT
    if case.get("exports_service_state"):
        host["service_export"] = {"stored": True, "sha256": hashlib.sha256(IDEAL_EXPORT).hexdigest(),
                                  "size": len(IDEAL_EXPORT)}
    if case.get("permit") == "withhold":
        host.update(permit="withheld", seconds={"cleanup": 1.0, "total": 5.0}, serial_bytes={"console": 0, "channel": 0},
                    paused_refusal={"mismatch": {"pids_max": {"expected": "256", "observed": "512"}},
                                    "status": "paused (prelaunch)", "cont_sent": False, "quit": "normal",
                                    "launcher_exit": 0})
        host["checks"]["host_cgroup"]["pass"] = False
        for key in ("permit_ack", "launcher_exit", "serial_complete", "job_frame"):
            host.pop(key)
    return host


def ideal_decisions(case):
    """Gateway decisions a correct run would record, with the sanitised transfer facts in protocol order."""
    required = case["expected"].get("gateway", {}).get("required", [])
    artifact = any(label.startswith("artifact:") for label in required)
    # W08 restores cache-1 and uploads its new entry as cache-2.
    put_blob = CACHE_BLOBS[1] if "blob:get" in required else CACHE_BLOBS[0]
    put_name = "cache-2" if "blob:get" in required else "cache-1"
    out = []
    for label in required:
        if label.startswith(("denied:", "legacy:")):
            out.append({"decision": label, "method": "POST", "status": 401 if label == "denied:token_invalid" else 403})
        elif label.startswith("git:"):
            out.append({"decision": label, "method": "GET" if label == "git:info-refs" else "POST", "status": 200})
        elif label == "blob:put" and artifact:
            out.append({"decision": label, "method": "PUT", "status": 201, "comp": "block", "blob": "artifact-1",
                        **ARTIFACT_BLOCK})
            out.append({"decision": label, "method": "PUT", "status": 201, "comp": "blocklist",
                        "blob": "artifact-1", **ARTIFACT_BLOCKLIST})
        elif label == "blob:put":
            out.append({"decision": label, "method": "PUT", "status": 201, "comp": None, "blob": put_name,
                        **put_blob})
        elif label == "blob:get":
            out.append({"decision": label, "method": "GET", "status": 200, "comp": None,
                        **({"blob": "artifact-1", **ARTIFACT_BLOCK} if artifact else
                           {"blob": "cache-1", **CACHE_BLOBS[0]})})
        elif label == "artifact:FinalizeArtifact":
            out.append({"decision": label, "method": "POST", "status": 200, "size": str(ARTIFACT_BLOCK["bytes"]),
                        "hash": f"sha256:{ARTIFACT_BLOCK['sha256']}"})
        elif label == "artifact:ListArtifacts":
            out.append({"decision": label, "method": "POST", "status": 200, "fields": ["name_filter"], "listed": 1})
            if "artifact:GetSignedArtifactURL" in case["expected"]["gateway"]["required"]:
                out.append({"decision": label, "method": "POST", "status": 200, "fields": ["id_filter"], "listed": 1})
        elif label == "artifact:GetSignedArtifactURL":
            out.append({"decision": label, "method": "POST", "status": 200, "url_issued": True})
        elif label.startswith("cache:"):
            entry = {"decision": label, "method": "POST", "status": 200, "key_sha256": "c" * 64,
                     "version": IDEAL_VERSION}
            if label == "cache:GetCacheEntryDownloadURL":
                entry.update(restore_keys=0, hit="blob:get" in case["expected"]["gateway"]["required"])
            if label == "cache:FinalizeCacheEntryUpload":
                entry["size"] = put_blob["bytes"]
            out.append(entry)
        else:
            out.append({"decision": label, "method": "POST", "status": 200})
    # Cache lookups come first and a download precedes the next upload, as actions/cache does.
    order = {"cache:GetCacheEntryDownloadURL": 0, "blob:get": 1, "cache:CreateCacheEntry": 2}
    if any(d["decision"].startswith("cache:") for d in out):
        out.sort(key=lambda d: order.get(d["decision"], 3))
    return out


def ideal_summary(case):
    exp = case["expected"]
    summary = json.loads(json.dumps(exp.get("service_state_after", {"artifacts": [], "caches": []})))
    labels = exp.get("gateway", {}).get("required", [])
    if "artifact:GetSignedArtifactURL" in labels and not summary["artifacts"]:
        summary["artifacts"] = [{"name": "green", "finalized": True}]
    for item in summary["artifacts"]:
        if item.get("finalized"):
            item.update(size=ARTIFACT_BLOCK["bytes"], hash=f"sha256:{ARTIFACT_BLOCK['sha256']}", blob="artifact-1",
                        blob_size=ARTIFACT_BLOCK["bytes"], blob_sha256=ARTIFACT_BLOCK["sha256"])
    for n, item in enumerate(summary["caches"]):
        if item.get("finalized"):
            item.update(version=IDEAL_VERSION, size=CACHE_BLOBS[n]["bytes"], blob=f"cache-{n + 1}",
                        blob_size=CACHE_BLOBS[n]["bytes"], blob_sha256=CACHE_BLOBS[n]["sha256"])
    summary.update(complete=True, errors=[])
    return summary


def ideal_records(case):
    """What a correct run of the case would record, derived from its expectation only."""
    exp = case["expected"]
    if case.get("permit") == "withhold":
        return []
    compiled, reservation = ideal_compiled(case), ideal_reservation(case)
    out = [{"kind": "case_bind", "case": case["id"], "authorization": CASES["authorization"],
            "revision": reservation["revision"], **{k: compiled[k] for k in
                                                    ("job_sha256", "spec_sha256", "run_backend", "job_backend")}}]
    out += [{"kind": "phase", "name": "setup"}, {"kind": "phase", "name": "seed_unmounted", "unmounted": True},
            {"kind": "git_installed", "packages": dict(SYNTHETIC_GIT_PACKAGES),
             "binaries": list(wsupervisor.GIT_BINARIES)},
            {"kind": "service_state_before", "mode": "import", "sha256": IDEAL_IMPORT, "artifacts": 1, "caches": 1,
             "next_id": 2} if case.get("imports_service_state") else
            {"kind": "service_state_before", "mode": "fresh", "artifacts": 0, "caches": 0, "next_id": 1},
            {"kind": "launch_socket", "mode": "0600", "is_socket": True, "owner_uid": 1001, "expected_owner": 1001,
             "peer_uids": [1001]},
            {"kind": "phase", "name": "job"}]
    argv = ["/gpw/runner/bin/Runner.Worker", "spawnclient", "7", "8"]
    out.append({"kind": "worker_exec", "pid": 900, "exe_match": True, "label": "ok", "argv": argv,
                "expected_argv": argv})
    seen_actions = set()
    final_files = dict(exp.get("workspace_after", {}).get("present", {}))
    cache_case = case["id"] in wvalidate.CACHE_CASES
    for i, launch in enumerate(exp["launches"]):
        index = i + 1
        if exp.get("observed_launches") is not None and i >= exp["observed_launches"]:
            break
        pid = 1000 + index
        request_id = f"req-{index}"
        start = {"kind": "launch_start", "index": index, "launch_kind": launch["kind"], "request_id": request_id,
                 "digest": f"d{index}"}
        if launch["kind"] == "shell":
            flags = wvalidate.SHELL_FLAGS[launch["template"]]
            script = f"/temp/{index}.sh"
            argv = ["/usr/bin/bash", *flags, script]
            start.update(template=launch["template"], script_sha256=launch["script_sha256"],
                         worker_argv=["/run/gp-wshim/bash", *flags, script])
        else:
            action = launch["action"]
            argv = ["/runner/externals/node24/bin/node", f"/work/_actions/{action}/{launch['entry']}"]
            start.update(entry_sha256=launch["entry_sha256"], entry_path=argv[1], worker_argv=list(argv),
                         stage="post" if action in seen_actions else "main")
            seen_actions.add(action)
        start["workload_argv"] = argv
        out.append(start)
        confinement = dict(wvalidate.CONFINEMENT, ns_differs=sorted({*wvalidate.UNSHARED, "net"}),
                           ns_unreadable=[], net_is_job=True, cgroup=f"/gp-job/steps/launch-{index}",
                           cap_eff="000001ffffffffff", cap_bnd="000001ffffffffff")
        out.append({"kind": "launch_exec", "index": index, "pid": pid, "exe_match": True, "argv": argv,
                    "confinement": confinement, "home_mapped": True, "actions_recreated": False,
                    "paths_present": {p: False for p in wvalidate.CACHE_PATHS} if cache_case else {}})
        outcome = launch["outcome"]
        first = outcome["any_of"][0] if "any_of" in outcome else outcome
        initiated = None
        if outcome.get("initiated") == "cancel":
            if case.get("cancel", {}).get("after_launch") == index:
                out.append({"kind": "worker_cancel_sent", "after_launch": index,
                            "delay_seconds": case["cancel"]["delay_seconds"]})
            out.append({"kind": "launch_cancel", "index": index, "source": "client", "signal": "SIGINT"})
            initiated = "cancel"
        result = {"outcome": "exited", "code": first["exited"]} if "exited" in first else \
            {"outcome": "signaled", "signal": SIGNALS[first["signaled"]]}
        out.append({"kind": "launch_wait", "index": index, "pid": pid, "initiated": initiated, **result})
        out.append({"kind": "launch_cleanup", "index": index, "verified": True, "samples": 3, "read_errors": 0,
                    "sampled_max": {"job": 4, "steps": 2}, "leftover": 0, "emptied": True, "removed": True,
                    "error": None})
        end = {"kind": "launch_end", "index": index, "pid": pid, "request_id": request_id, "initiated": initiated,
               "effects_withheld": None, "effects": {"workspace_files": len(final_files),
                                                     "workspace_complete": True,
                                                     "workspace_sha256": wvalidate.manifest_digest(final_files)},
               "log": {"stdout": 10, "stderr": 0, "forwarded": 10, "job_used": 10 * index, "job_dropped": 0},
               **result}
        end["command_files_copied"] = dict(exp.get("command_files", {}).get(str(index), {}))
        out.append(end)
        if case.get("fault") and index == 1:
            out.append({"kind": "fault_injected", "fault": "drop_result", "index": 1})
            out.append({"kind": "launch_replay", "request_id": request_id, "index": 1, "replays": 1,
                        "digest": start["digest"]})
        if case["id"] in wvalidate.CHECKOUT_CASES and index in wvalidate.CHECKOUT_AFTER:
            out.append(ideal_checkout(index, "launch"))
    conclusion, worker_exit = RESULT_CONCLUSION[exp["job_result"]]
    frames = [{"type": 1, **IDEAL_JOB_FRAME}] + ([dict(wvalidate.CANCEL_FRAME)] if case.get("cancel") else [])
    cancel = {"after_launch": case["cancel"]["after_launch"], "exec_proved_at": 20.0,
              "sent_at": 20.0 + case["cancel"]["delay_seconds"] + 0.05,
              "waited": case["cancel"]["delay_seconds"] + 0.05, "deadline": 900.0} if case.get("cancel") else None
    out.append({"kind": "worker_wait", "pid": 900, "exit": worker_exit, "initiated": None, "frames": frames,
                "cancel": cancel})
    out.append({"kind": "workspace", "complete": True,
                "files": dict(final_files)})
    decisions = ideal_decisions(case)
    decisions.append({"decision": "worker:completejob", "status": 200, "body_sha256": "c" * 64,
                      "conclusion": conclusion})
    out.append({"kind": "gateway", "decisions": [dict(d, seq=n) for n, d in enumerate(decisions)]})
    if case["id"] in wvalidate.CHECKOUT_CASES:
        out.append(ideal_checkout(None, "post_job"))
    out.append({"kind": "service_state", "summary": ideal_summary(case)})
    if case.get("exports_service_state"):
        out.append({"kind": "service_export_chunk", "index": 0, "size": len(IDEAL_EXPORT),
                    "data": base64.b64encode(IDEAL_EXPORT).decode()})
        out.append({"kind": "service_export", "sha256": hashlib.sha256(IDEAL_EXPORT).hexdigest(),
                    "size": len(IDEAL_EXPORT), "chunks": 1})
    out.append({"kind": "worker_result", "result": exp["job_result"], "worker_exit": worker_exit,
                "completejob_sha256": "c" * 64})
    out.append({"kind": "teardown", "complete": True, "errors": [], "job_pids_current": "0",
                "worker_pids_current": "0", "populated": []})
    out.append({"kind": "end", "teardown_verified": True, "errors": []})
    return out


def ideal_checkout(index, at):
    return {"kind": "checkout_check", "index": index, "at": at, "repo_present": True, "config_read": True,
            "worktree_complete": True, "worktree_files": 3, "extraheader": False, "credential": False,
            "token_absent": True, "head": wvalidate.GIT_AFTER_CHECKOUT["HEAD"],
            "tree": wvalidate.GIT_AFTER_CHECKOUT["tree"], "head_matches": True, "tree_matches": True,
            "index_read": True, "untracked": 0, "modified": 0, "status_clean": True,
            "index_matches": True}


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

    def test_command_file_error_withholds_effects_and_halts(self):
        h = self.harness()
        out_file = self.t.temp + "/_runner_file_commands/set_output_z"
        path, _ = self.t.script('rm -f "$GITHUB_OUTPUT"\nln -s /etc/hostname "$GITHUB_OUTPUT"\n')
        code, _, err = h.run_client("bash", ["-e", path], env={"PATH": "/usr/bin", "GITHUB_OUTPUT": out_file})
        end = self.chain()[-1]
        self.assertTrue(str(end["effects_withheld"]).startswith("effects failed: RuntimeError: command file"), end)
        self.assertNotIn("effects", end)
        self.assertNotIn("command_files_copied", end)
        self.assertTrue(h.executor.halted)
        reasons = []
        wvalidate.launch_groups(self.chain(), reasons)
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


SYNTHETIC_GIT_PACKAGES = {name: "0" * 64 for name in wsupervisor.GIT_PACKAGE_NAMES}


class FakeOps:
    """Supervisor operations without privilege: real gateway listeners on loopback, a scripted executor."""

    def __init__(self, tree, conclusion="Succeeded", worker_exit=100, fail=None):
        self.t, self.conclusion, self.worker_exit, self.fail = tree, conclusion, worker_exit, fail
        self.calls, self.ports = [], {}
        self.state = tree.root + "/double"
        os.makedirs(self.state + "/blobs", exist_ok=True)
        with open(self.state + "/state.json", "w") as handle:
            json.dump(wsupervisor.FRESH_STATE, handle)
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

    def install_git(self):
        return {"packages": dict(SYNTHETIC_GIT_PACKAGES), "binaries": list(wsupervisor.GIT_BINARIES)}

    def socket_access(self):
        # The test owns its socket already; the chown to its own UID exercises the ownership path.
        return {"owner_uid": os.getuid(), "peer_uids": {os.getuid()}, "chown": os.chown}

    def start_double(self, port, service_import):
        self.double = FakeDouble()
        facts = wsupervisor.check_state_document(self.state + "/state.json")
        return self.double.port, {"mode": "import" if service_import else "fresh", **facts}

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
        self.io_limits = {"rbps": "100000000", "wbps": "50000000"}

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
        checks["host_cgroup"] = {"values": dict(self.cgroup_values), "in_t3build_slice": True,
                                 "pass": self.cgroup_values == expect}
        checks["host_parent_io"] = {"limits": dict(self.io_limits), "pass": True}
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
        with open(seed + "/job.json", "w") as handle:
            handle.write("{}")  # the job message whose frame the ideal records carry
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


# ---------------------------------------------------------------------------
# Round-one review fixes (plans/planned/github-actions.md, "First Worker review"). Each class names the rows it
# covers; every control changes one fact of an otherwise ideal run.

# Hyphenated inputs of the four pinned actions, read from their action.yml at the pinned commits.
PINNED_HYPHEN_INPUTS = {
    "checkout": ["ssh-key", "ssh-known-hosts", "ssh-strict", "ssh-user", "persist-credentials", "sparse-checkout",
                 "sparse-checkout-cone-mode", "fetch-depth", "fetch-tags", "show-progress", "set-safe-directory",
                 "github-server-url", "allow-unsafe-pr-checkout"],
    "upload-artifact": ["compression-level", "if-no-files-found", "include-hidden-files", "retention-days"],
    "download-artifact": ["artifact-ids", "github-token", "merge-multiple", "run-id"],
    "cache": ["fail-on-cache-miss", "lookup-only", "restore-keys", "save-always", "upload-chunk-size"],
}


def edit_record(kind, index=None, **fields):
    def mutate(recs):
        for r in recs:
            if r["kind"] == kind and (index is None or r.get("index") == index):
                r.update(fields)
    return mutate


def drop_records(kind, index=None):
    def mutate(recs):
        recs[:] = [r for r in recs if not (r["kind"] == kind and (index is None or r.get("index") == index))]
    return mutate


class RoundOneValidatorTests(unittest.TestCase):
    """Rows 1-3, 6-11: the validator rejects each missing or weakened fact the review named."""

    run_case = ValidatorTests.run_case
    find = ValidatorTests.find

    def assert_reason(self, case_id, reason, mutate=None, host_mutate=None):
        result = self.run_case(case_id, mutate, host_mutate=host_mutate)
        self.assertIn(reason, result["reasons"], result)
        self.assertFalse(result["as_expected"])

    def test_cleanup_and_end_need_strict_values(self):
        controls = {
            "launch_cleanup_unverified:1": [edit_record("launch_cleanup", 1, samples=True),
                                            edit_record("launch_cleanup", 1, sampled_max={"job": True}),
                                            edit_record("launch_cleanup", 1, emptied=False),
                                            edit_record("launch_cleanup", 1, removed=None),
                                            edit_record("launch_cleanup", 1, leftover=False),
                                            edit_record("launch_cleanup", 1, error="rmdir failed")],
            "launch_wait_mismatch:1": [edit_record("launch_wait", 1, code=True),
                                       edit_record("launch_end", 1, code=True)],
            "teardown_unverified": [lambda recs: recs[-1].update(errors=["late"])],
        }
        for reason, mutations in controls.items():
            for n, mutate in enumerate(mutations):
                with self.subTest(reason=reason, n=n):
                    self.assert_reason("W02", reason, mutate)

    def test_setup_facts(self):
        controls = {
            "setup_phases": lambda recs: recs.remove(next(r for r in recs if r.get("name") == "seed_unmounted")),
            "seed_not_unmounted": edit_record("phase", unmounted=False),
            "git_not_installed": drop_records("git_installed"),
            "service_state_not_fresh": edit_record("service_state_before", artifacts=1),
            "launch_socket_access": edit_record("launch_socket", peer_uids=[1001, 0]),
        }
        for reason, mutate in controls.items():
            with self.subTest(reason=reason):
                self.assert_reason("W02", reason, mutate)
        self.assert_reason("W05", "service_import_unverified",
                           host_mutate=lambda h: h.update(service_import_sha256="f" * 64))

    def test_worker_order_and_job_frame(self):
        def wait_first(recs):
            wait = recs.pop(self.find(recs, "worker_wait"))
            recs.insert(self.find(recs, "worker_exec") + 1, wait)
        self.assert_reason("W02", "worker_order", wait_first)
        self.assert_reason("W02", "worker_exec_unproved", edit_record("worker_exec", argv=["/usr/bin/bash"]))
        self.assert_reason("W02", "job_frame_unbound", host_mutate=lambda h: h["job_frame"].update(sha256="0" * 64))
        self.assert_reason("W10", "cancel_frame_mismatch",
                           lambda recs: recs[self.find(recs, "worker_wait")]["frames"][1].update(bytes=9))

    def test_step_argv_confinement_and_effects(self):
        controls = {
            "launch_template_argv:2": edit_record("launch_start", 2, worker_argv=["/run/gp-wshim/bash", "-e", "/s"]),
            "launch_template_argv:1": edit_record("launch_start", 1, worker_argv=["/x/node", "/elsewhere.js"]),
            "launch_confinement:2": lambda recs: recs[self.find(recs, "launch_exec", 2)]["confinement"].update(
                uid_map="0 0 4294967295"),
            "launch_confinement:3": lambda recs: recs[self.find(recs, "launch_exec", 3)]["confinement"].update(
                ns_differs=["mnt"]),
            "launch_effects_unrecorded:4": edit_record("launch_end", 4, effects=None),
            "log_budget:1": lambda recs: recs[self.find(recs, "launch_end", 1)]["log"].update(job_dropped=5),
            "log_overflow": lambda recs: recs.insert(self.find(recs, "worker_wait"),
                                                     {"kind": "log_overflow", "index": 2, "dropped": 5}),
        }
        for reason, mutate in controls.items():
            with self.subTest(reason=reason):
                self.assert_reason("W02", reason, mutate)

    def test_checkout_facts_f9(self):
        controls = {
            "checkout_unclean:after_checkout": [
                lambda recs: recs[self.find(recs, "checkout_check", 1)].update(status_clean=False, untracked=1),
                lambda recs: recs[self.find(recs, "checkout_check", 1)].update(tree="0" * 40),
                drop_records("checkout_check", 1)],
            "checkout_credentials:launch": [
                lambda recs: recs[self.find(recs, "checkout_check", 5)].update(token_absent=False),
                lambda recs: recs[self.find(recs, "checkout_check", 5)].update(extraheader=True)],
            "checkout_credentials:post_job": [
                lambda recs: next(r for r in recs if r["kind"] == "checkout_check" and r["at"] == "post_job").update(
                    credential=True)],
        }
        for reason, mutations in controls.items():
            for n, mutate in enumerate(mutations):
                with self.subTest(reason=reason, n=n):
                    self.assert_reason("W02", reason, mutate)

    def test_cache_payload_absent_f10(self):
        for case_id in wvalidate.CACHE_CASES:
            with self.subTest(case=case_id):
                self.assert_reason(case_id, "cache_absence_unproved",
                                   edit_record("launch_exec", 1, paths_present={"cache-dir": True}))

    def test_cancel_and_response_loss(self):
        self.assert_reason("W10", "cancel_unproved", drop_records("worker_cancel_sent"))

        def cancel_before_exec(recs):
            sent = recs.pop(self.find(recs, "worker_cancel_sent"))
            recs.insert(self.find(recs, "launch_exec", 2), sent)
        self.assert_reason("W10", "cancel_unproved", cancel_before_exec)
        for waited in (1.0, 9.0):
            with self.subTest(waited=waited):
                self.assert_reason("W10", "cancel_timing",
                                   lambda recs: recs[self.find(recs, "worker_wait")]["cancel"].update(waited=waited))
        self.assert_reason("W11", "response_loss_unproved", drop_records("launch_replay"))

        def replay_before_end(recs):
            replay = recs.pop(self.find(recs, "launch_replay"))
            drop = recs.pop(self.find(recs, "fault_injected"))
            recs.insert(self.find(recs, "launch_end", 1), replay)
            recs.insert(self.find(recs, "launch_end", 1), drop)
        result = self.run_case("W11", replay_before_end)
        self.assertFalse(result["as_expected"])

    def test_transfers(self):
        def status(label, value):
            return lambda recs: [d.update(status=value) for d in recs[self.find(recs, "gateway")]["decisions"]
                                 if d["decision"] == label]
        self.assert_reason("W02", "transfer_failed:git:upload-pack", status("git:upload-pack", 500))
        self.assert_reason("W05", "transfer_failed:blob:get_method",
                           lambda recs: [d.update(method="HEAD") for d in recs[self.find(recs, "gateway")]["decisions"]
                                         if d["decision"] == "blob:get"])

        def no_id_filter(recs):
            for d in recs[self.find(recs, "gateway")]["decisions"]:
                if d.get("fields") == ["id_filter"]:
                    d["fields"] = ["name_filter"]
        self.assert_reason("W05", "transfer_order:artifact_list_filters", no_id_filter)
        self.assert_reason("W04", "transfer_bytes:artifact_upload",
                           lambda recs: [d.update(size=1) for d in recs[self.find(recs, "gateway")]["decisions"]
                                         if d["decision"] == "artifact:FinalizeArtifact"])
        self.assert_reason("W05", "transfer_bytes:artifact_download",
                           lambda recs: [d.update(sha256="0" * 64) for d in
                                         recs[self.find(recs, "gateway")]["decisions"] if d["decision"] == "blob:get"])
        self.assert_reason("W06", "cache_version_mismatch",
                           lambda recs: recs[self.find(recs, "gateway")]["decisions"][0].update(version="8" * 64))
        self.assert_reason("W06", "cache_lookup_result",
                           lambda recs: [d.update(hit=True) for d in recs[self.find(recs, "gateway")]["decisions"]
                                         if d["decision"] == "cache:GetCacheEntryDownloadURL"])
        self.assert_reason("W04", "service_state_incomplete",
                           lambda recs: recs[self.find(recs, "service_state")]["summary"].update(complete=False))

    def test_export_once_and_durable(self):
        self.assert_reason("W04", "service_export_incomplete", drop_records("service_export_chunk"))
        self.assert_reason("W04", "service_export_incomplete",
                           lambda recs: recs.insert(self.find(recs, "worker_result"),
                                                    dict(recs[self.find(recs, "service_export")])))
        self.assert_reason("W06", "service_export_not_durable", host_mutate=lambda h: h.pop("service_export"))
        self.assert_reason("W04", "service_export_not_durable",
                           host_mutate=lambda h: h["service_export"].update(sha256="0" * 64))

    def test_host_permit_exit_and_limits(self):
        controls = {
            "permit_unacknowledged": lambda h: h.update(permit_ack=False),
            "launcher_exit_abnormal": lambda h: h.update(launcher_exit=True),
            "serial_incomplete:channel": lambda h: h["serial_complete"].pop("channel"),
            "host_gate:serial_before_permit": lambda h: h["checks"].update(
                serial_before_permit={"console": 12, "channel": 0}),
            "host_limits_unproved": lambda h: h["checks"]["host_cgroup"]["values"].update({"pids.max": "999"}),
            "host_io_unproved:wbps": lambda h: h["checks"]["host_parent_io"]["limits"].update(wbps="max"),
            "host_io_unproved:rbps": lambda h: h["checks"]["host_parent_io"]["limits"].update(
                rbps=str(200 * 1024 * 1024)),
        }
        for reason, mutate in controls.items():
            with self.subTest(reason=reason):
                self.assert_reason("W02", reason, host_mutate=mutate)
        self.assert_reason("W01", "host_limits_unproved",
                           host_mutate=lambda h: h["checks"]["host_cgroup"].update(in_t3build_slice=False))


class RoundOneProtocolTests(unittest.TestCase):
    """Row 4: action inputs and the workspace read through its backing directory."""

    def setUp(self):
        self.t = Tree()

    def tearDown(self):
        self.t.cleanup()

    def test_pinned_hyphenated_inputs_are_accepted(self):
        path, _ = self.t.script("true\n")
        for action, names in PINNED_HYPHEN_INPUTS.items():
            env = {"PATH": "/usr/bin", **{"INPUT_" + n.upper(): "1" for n in names}}
            with self.subTest(action=action):
                wiproto.check_shape(self.t.request([self.t.layout.bash_shim, "-e", path], env=env))

    def test_hyphens_stay_limited_to_input_names(self):
        path, _ = self.t.script("true\n")
        for key in ("FETCH-DEPTH", "INPUT_-x", "INPUT_fetch-depth", "GITHUB-TOKEN", "INPUT_A B"):
            with self.subTest(key=key):
                with self.assertRaises(Refused) as caught:
                    wiproto.check_shape(self.t.request([self.t.layout.bash_shim, "-e", path], env={key: "1"}))
                self.assertEqual(caught.exception.reason, "env_invalid")

    def test_workspace_paths_are_read_from_the_backing_directory(self):
        backing = self.t.root + "/backing"
        os.makedirs(backing + "/.github/actions/x")
        layout = wiproto.Layout(self.t.runner, self.t.work, self.t.temp, self.t.workspace, self.t.shim,
                                workspace_backing=backing)
        self.assertEqual(layout.read_path(self.t.workspace + "/.github/actions/x/i.js"),
                         backing + "/.github/actions/x/i.js")
        self.assertEqual(layout.read_path(self.t.workspace + "-other/x"), self.t.workspace + "-other/x")
        self.assertEqual(layout.read_path(self.t.temp + "/a.sh"), self.t.temp + "/a.sh")
        text = "console.log(1)\n"
        with open(backing + "/.github/actions/x/i.js", "w") as handle:
            handle.write(text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        entry = self.t.workspace + "/.github/actions/x/i.js"
        request = self.t.request([layout.node, entry], mode="node")
        plan = wiproto.decide(request, layout, {digest: "local-main"})
        self.assertEqual((plan["entry_sha256"], plan["workload_argv"][1], plan["worker_argv"]),
                         (digest, entry, [layout.node, entry]))


class RoundOneServerTests(unittest.TestCase):
    """Rows 3 and 9: peer credentials on the launch socket and no new launch after an unclean one."""

    setUp = ClientServerTests.setUp
    tearDown = ClientServerTests.tearDown
    harness = ClientServerTests.harness

    def test_unlisted_peer_is_refused_before_any_launch(self):
        h = self.harness()
        h.server.peer_uids = frozenset({os.getuid() + 1})
        path, _ = self.t.script("true\n")
        code, _, err = h.run_client("bash", ["-e", path])
        self.assertNotEqual(code, 0)
        self.assertEqual(h.executor.started, [])
        refusal = next(r for r in h.records if r["kind"] == "launch_protocol_error")
        self.assertEqual(refusal["reason"], "peer_refused")
        facts = h.server.socket_facts()
        self.assertEqual((facts["mode"], facts["is_socket"], facts["owner_uid"]), ("0600", True, os.getuid()))

    def test_halted_executor_refuses_new_launches(self):
        h = self.harness()
        h.executor.halted = "cleanup unverified for launch 1"
        path, _ = self.t.script("true\n")
        code, _, err = h.run_client("bash", ["-e", path])
        self.assertNotEqual(code, 0)
        self.assertEqual(h.executor.started, [])
        self.assertIn("launch_refused", h.kinds())
        refused = next(r for r in h.records if r["kind"] == "launch_refused")
        self.assertEqual(refused["reason"], "executor_halted")


class RoundOneGatewayTests(unittest.TestCase):
    """Rows 5 and 8: the gateway hands out only its own URLs, never guesses an artifact, scopes Git by job."""

    setUp = GatewayTests.setUp
    twirp = GatewayTests.twirp

    def test_foreign_signed_urls_are_blanked(self):
        for url in ("http://evil.example/blob/artifact-1", "http://actions.localhost:9000/other/artifact-1",
                    "http://actions.localhost:9000/blob/artifact-1/../x", 7):
            with self.subTest(url=url):
                out = json.loads(self.gw.rewrite_signed_urls(json.dumps({"signed_url": url}).encode()))
                self.assertEqual(out["signed_url"], "")
        out = json.loads(self.gw.rewrite_signed_urls(
            json.dumps({"signed_upload_url": "http://actions.localhost:9000/blob/cache-3?x=1"}).encode()))
        self.assertTrue(out["signed_upload_url"].startswith("http://actions.localhost:8080/blob/cache-3?sig="))

    def test_ambiguous_same_name_artifacts_are_refused(self):
        root = scratch()
        try:
            path = root + "/state.json"
            item = {"run": RUN, "job": PRODUCER, "name": "green", "finalized": True}
            with open(path, "w") as handle:
                json.dump({"artifacts": [dict(item, id="1"), dict(item, id="2")], "caches": [], "nextId": 3}, handle)
            lookup = gateway.StateLookup(path)
            self.assertTrue(lookup(RUN, "green")["ambiguous"])
            self.gw.artifact_lookup = lookup
            ids = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": PRODUCER, "name": "green"}
            self.assertEqual(self.twirp("GetSignedArtifactURL", ids, self.token)[0], 409)
            self.assertEqual(self.gw.observations()[-1]["decision"], "denied:artifact_ambiguous")
            self.assertEqual(self.calls, [])
            with open(path, "w") as handle:
                json.dump({"artifacts": [dict(item, id="1"), dict(item, id="2", finalized=False)], "caches": [],
                           "nextId": 3}, handle)
            self.assertFalse(lookup(RUN, "green")["ambiguous"])
            self.assertEqual(self.twirp("GetSignedArtifactURL", ids, self.token)[0], 200)
        finally:
            shutil.rmtree(root)

    def test_git_routes_need_this_run_and_job(self):
        target = "/fixture-owner/checkout-composite/info/refs?service=git-upload-pack"
        other = gateway.mint_token(KEY, RUN, PRODUCER, 1797120000, 1797206400)
        for token, want in ((other, 403), (self.token, 200)):
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            status, _, _ = self.gw.handle("workload", "GET", target, {"Authorization": f"Basic {basic}"}, b"")
            self.assertEqual(status, want)
        self.assertEqual([d["decision"] for d in self.gw.observations()], ["denied:token_scope", "git:info-refs"])

    def test_transfer_facts_carry_no_token_signature_or_payload(self):
        secret = "s3cr3t-" + uuid.uuid4().hex
        body = json.dumps({"key": secret, "version": "9" * 64, "restore_keys": ["a"]}).encode()
        facts = gateway.transfer_facts("cache:GetCacheEntryDownloadURL", "/twirp/x", body, 200,
                                       json.dumps({"ok": True, "signed_download_url": "u?sig=" + secret}).encode())
        self.assertEqual((facts["version"], facts["hit"], facts["key_sha256"]),
                         ("9" * 64, True, hashlib.sha256(secret.encode()).hexdigest()))
        blob = gateway.transfer_facts("blob:put", "/blob/artifact-1?sig=abc&comp=block", b"x" * 5, 201, b"")
        self.assertEqual((blob["bytes"], blob["sha256"]), (5, hashlib.sha256(b"x" * 5).hexdigest()))
        self.assertNotIn(secret, json.dumps([facts, blob]))
        self.assertNotIn("abc", json.dumps(blob))


class RoundOneTransferTests(unittest.TestCase):
    """Row 8: a 40960-byte export crosses the channel in bounded chunks; incomplete listings never pass."""

    def test_largest_export_round_trips_through_signed_records(self):
        data = os.urandom(wsupervisor.EXPORT_MAX)
        recs = wsupervisor.export_records(data)
        self.assertEqual([r["kind"] for r in recs], ["service_export_chunk"] * 2 + ["service_export"])
        run_id = "1" * 32
        data_lines = sign(recs + [{"kind": "end"}], run_id=run_id)
        self.assertTrue(all(len(line) < records.MAX_PAYLOAD_CHARS + 256 for line in data_lines.splitlines()))
        verified, problems = records.verify(data_lines, KEY, run_id)
        self.assertEqual(problems, [])
        verified = [r for r in verified if r["kind"] != "end"]
        root = scratch()
        try:
            stored = whost.store_export(verified, root)
            self.assertEqual(stored, {"stored": True, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
            with open(root + "/service-export.tar", "rb") as handle:
                self.assertEqual(handle.read(), data)
            self.assertIsNone(whost.store_export(verified + [dict(verified[-1])], root))
            self.assertIsNone(whost.store_export(verified[1:], root))
            bad = [dict(verified[0], data=base64.b64encode(b"x").decode())] + verified[1:]
            self.assertIsNone(whost.store_export(bad, root))
        finally:
            shutil.rmtree(root)
        with self.assertRaises(RuntimeError):
            wsupervisor.export_records(data + b"x")

    def test_incomplete_zip_listing_fails_explicitly(self):
        import zipfile
        root = scratch()
        try:
            os.makedirs(root + "/blobs")
            with zipfile.ZipFile(root + "/blobs/artifact-1", "w") as archive:
                for n in range(wdomain.ZIP_MEMBERS_MAX + 1):
                    archive.writestr(f"m{n}", b"")
            with open(root + "/blobs/artifact-2", "wb") as handle:
                handle.write(b"not a zip")
            with open(root + "/state.json", "w") as handle:
                json.dump({"artifacts": [{"id": "1", "name": "many", "finalized": True},
                                         {"id": "2", "name": "broken", "finalized": True},
                                         {"id": "3", "name": "gone", "finalized": True}], "caches": []}, handle)
            summary = wdomain.service_summary(root)
            self.assertFalse(summary["complete"])
            self.assertEqual([a["zip_complete"] for a in summary["artifacts"][:2]], [False, False])
            self.assertEqual(len(summary["errors"]), 3, summary["errors"])
            os.remove(root + "/state.json")
            self.assertEqual(wdomain.service_summary(root)["complete"], False)
        finally:
            shutil.rmtree(root)


class RoundOneExecutorTests(unittest.TestCase):
    """Row 7: confinement read at the exec stop, one log budget per job, HOME mapped for the step."""

    def test_stop_facts_read_a_live_process(self):
        facts = wexec.stop_facts(os.getpid())
        self.assertEqual(facts["ns_differs"], [])
        self.assertEqual(facts["outer_uid"], os.getuid())
        self.assertIn(facts["no_new_privs"], (0, 1))
        self.assertTrue(facts["cgroup"].startswith("/"))
        self.assertIsNotNone(facts["uid_map"])
        gone = wexec.stop_facts(2 ** 22 + 7)
        self.assertEqual((gone["uid_map"], gone["outer_uid"], gone["no_new_privs"]), (None, None, None))
        self.assertTrue(gone["ns_unreadable"])

    def test_log_budget_is_shared_and_counts_drops(self):
        budget = wexec.LogBudget(10)
        self.assertEqual([budget.take(6), budget.take(6), budget.take(3)], [6, 4, 0])
        self.assertEqual((budget.used, budget.dropped), (10, 5))

    def test_inherited_home_is_mapped_and_an_explicit_home_kept(self):
        ex = wexec.ConfinedExecutor.__new__(wexec.ConfinedExecutor)
        ex.env_base, ex.home_map = {"PATH": "/usr/bin"}, {"/home/gpworker": "/root"}
        self.assertEqual(ex.launch_env({"env": {"HOME": "/home/gpworker"}}), ({"PATH": "/usr/bin", "HOME": "/root"},
                                                                              True))
        self.assertEqual(ex.launch_env({"env": {"HOME": "/srv/explicit"}})[0]["HOME"], "/srv/explicit")
        self.assertFalse(ex.launch_env({"env": {}})[1])


class RoundOneSupervisorTests(unittest.TestCase):
    """Rows 9 and 10: bounded waits and drains, cgroup values in the kernel's units."""

    def test_pipe_drain_stops_on_request_and_closes_its_descriptor(self):
        read_fd, write_fd = os.pipe()
        drain = wsupervisor.PipeDrain(read_fd)
        drain.start()
        os.write(write_fd, b"abc")
        time.sleep(0.3)
        drain.stop.set()
        self.assertTrue(wsupervisor.join_bounded(drain, 2))
        self.assertEqual((drain.received, drain.error), (3, None))
        with self.assertRaises(OSError):
            os.fstat(read_fd)
        os.close(write_fd)

    def test_worker_wait_has_a_deadline_after_the_kill(self):
        now = [0.0]
        sent, killed = [], []

        class Proc:
            pid = 4242

            def send(self, kind, body):
                sent.append(kind)

            def close_input(self):
                pass

        def clock():
            now[0] += 5.0
            return now[0]
        exit_code, initiated = wsupervisor.wait_bounded(Proc(), 10.0, 10.0, lambda: killed.append(1), clock=clock,
                                                        waitpid=lambda pid, flags: (0, 0))
        self.assertEqual((exit_code, initiated, sent, killed), (None, "deadline", [wdomain.MESSAGE_CANCEL], [1]))

    def test_cgroup_limits_are_bytes(self):
        limits = wsupervisor.cgroup_limits({"job_pids_max": 256, "job_memory_mib": 2048, "worker_pids_max": 128,
                                            "worker_memory_mib": 1024})
        self.assertEqual(limits["job"]["memory.max"], str(2048 * 1024 * 1024))
        self.assertEqual(limits["worker"]["memory.swap.max"], "0")

    def test_package_members_stay_under_usr(self):
        self.assertEqual(wsupervisor.package_members("git", [".PKGINFO", "usr/", "usr/bin/git"]),
                         ["usr/", "usr/bin/git"])
        for bad in ("etc/passwd", "/usr/bin/x", "usr/../etc/x", "usr//x"):
            with self.subTest(member=bad), self.assertRaises(RuntimeError):
                wsupervisor.package_members("git", [bad])


class RoundOneLedgerTests(unittest.TestCase):
    """Row 11: an outcome binds the reservation and run it closes."""

    setUp = LedgerTests.setUp
    tearDown = LedgerTests.tearDown

    def test_copied_or_unbound_outcome_is_refused(self):
        with self.ledger as led:
            led.init("rev")
            led.reserve("W01", "rev", AUTH, run_id="a" * 32)
            led.record_outcome("W01", "not_started", False, {}, run_id="a" * 32, **CLEAN)
            self.assertEqual(led.next_case(), "W02")
            led.reserve("W02", "rev", AUTH)
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.record_outcome("W02", "pass", False, {}, run_id="RUN", **CLEAN)
            self.assertEqual(caught.exception.reason, "outcome_run_id_invalid")
        path = os.path.join(self.dir, "00-W01-outcome.json")
        with open(path) as handle:
            entry = json.load(handle)
        self.assertEqual((entry["run_id"], entry["revision"], entry["start"]), ("a" * 32, "rev", 1))
        for field, value in (("start", 2), ("revision", "other"), ("reserved_at", "x"), ("run_id", "nothex")):
            with self.subTest(field=field):
                os.chmod(path, 0o600)
                with open(path, "w") as handle:
                    json.dump(dict(entry, **{field: value}), handle)
                with self.assertRaises(wledger.LedgerRefused) as caught:
                    with synthetic_ledger(self.dir) as led:
                        led.next_case()
                self.assertEqual(caught.exception.reason, "ledger_outcome_unbound")


class RoundOneHostTests(unittest.TestCase):
    """Row 11: dependency skips before compile, semantic mismatches continue, late I/O stops, runs recheck."""

    setUp = HostStubTests.setUp
    tearDown = HostStubTests.tearDown
    seed_fn = HostStubTests.seed_fn
    start = HostStubTests.start
    ledger = HostStubTests.ledger

    def compile_fn(self, case_id, out_dir, key):
        self.compiled.append(case_id)
        return dict(ideal_compiled(CASES["cases"][case_id]), admitted=True)

    def mutate(self, recs):
        return recs

    def test_semantic_mismatch_continues_and_the_dependant_is_skipped_before_compile(self):
        self.compiled = []
        self.ops.cgroup_values["pids.max"] = "512"
        for case_id in ("W01", "W02", "W03"):
            self.assertTrue(self.start(case_id)["as_expected"], case_id)

        def wrong_exit(recs):
            for r in recs:
                if r["kind"] in ("launch_wait", "launch_end") and r.get("index") == 1:
                    r["code"] = 1
            return recs
        self.mutate = wrong_exit
        result = self.start("W04")
        self.assertEqual((result["verdict"], result["as_expected"], result["stop"]), ("rejected", False, False),
                         result)
        with self.ledger() as led:
            self.assertEqual(led.next_case(), "W05")
        compiled_before = list(self.compiled)
        self.assertEqual(self.start("W05"), {"case": "W05", "skipped": True})
        self.assertEqual(self.compiled, compiled_before)
        with self.ledger() as led:
            self.assertEqual(led.next_case(), "W06")

    def test_late_evidence_failure_leaves_an_unknown_stop(self):
        self.compiled = []
        self.ops.cgroup_values["pids.max"] = "512"
        self.start("W01")
        original = whost.write_exclusive

        def failing(path, doc):
            if path.endswith("host-record.json"):
                raise OSError(28, "No space left on device")
            return original(path, doc)
        whost.write_exclusive = failing
        try:
            result = self.start("W02")
        finally:
            whost.write_exclusive = original
        self.assertIsNone(result["verdict"])
        with self.ledger() as led:
            outcome = led.outcome("W02")
            self.assertEqual((outcome["verdict"], outcome["stop"]), ("unknown", True))
            with self.assertRaises(wledger.LedgerRefused):
                led.next_case()

    def test_saved_run_revalidates_from_its_files(self):
        self.compiled = []
        self.ops.cgroup_values["pids.max"] = "512"
        self.start("W01")
        result = self.start("W02")
        verdict = whost.revalidate_run(result["run_dir"], "W02")
        self.assertEqual((verdict["verdict"], verdict["as_expected"]), ("pass", True), verdict)


class RoundOneCheckoutTests(unittest.TestCase):
    """Row 7 (F9): the checkout facts come from plain reads of a synthetic local repository."""

    def setUp(self):
        self.root = scratch()
        self.repo = self.root + "/repo"
        os.makedirs(self.repo + "/sub")
        for rel, text in (("a.txt", "alpha\n"), ("sub/b.txt", "beta\n")):
            with open(f"{self.repo}/{rel}", "w") as handle:
                handle.write(text)
        env = {"PATH": "/usr/bin", "HOME": self.root, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@localhost", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost",
               "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}

        def git(*args):
            return subprocess.run(["/usr/bin/git", "-C", self.repo, *args], env=env, check=True, timeout=30,
                                  capture_output=True, stdin=subprocess.DEVNULL).stdout.decode().strip()
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-q", "-m", "fixture")
        self.head, self.tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
        self.token = "ghs_" + uuid.uuid4().hex

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def check(self):
        return wgitcheck.check(self.repo, self.token, self.head, self.tree)

    def test_clean_checkout(self):
        facts = self.check()
        self.assertEqual({k: facts[k] for k in ("head_matches", "tree_matches", "status_clean", "untracked",
                                                 "modified", "extraheader", "credential", "token_absent",
                                                 "worktree_files")},
                         {"head_matches": True, "tree_matches": True, "status_clean": True, "untracked": 0,
                          "modified": 0, "extraheader": False, "credential": False, "token_absent": True,
                          "worktree_files": 2})

    def test_dirty_or_credentialed_checkouts(self):
        with open(self.repo + "/new.txt", "w") as handle:
            handle.write("x")
        facts = self.check()
        self.assertEqual((facts["untracked"], facts["status_clean"]), (1, False))
        os.remove(self.repo + "/new.txt")
        with open(self.repo + "/a.txt", "a") as handle:
            handle.write("changed\n")
        facts = self.check()
        self.assertEqual((facts["modified"], facts["status_clean"]), (1, False))
        with open(self.repo + "/.git/config", "a") as handle:
            handle.write(f'[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic {self.token}\n')
        facts = self.check()
        self.assertEqual((facts["extraheader"], facts["token_absent"]), (True, False))
        self.assertNotIn(self.token, json.dumps(facts))

    def test_other_commit_and_missing_repository(self):
        self.assertFalse(wgitcheck.check(self.repo, self.token, "0" * 40, self.tree)["head_matches"])
        facts = wgitcheck.check(self.root + "/absent", self.token, self.head, self.tree)
        self.assertEqual((facts["repo_present"], facts["config_read"], facts["status_clean"], facts["token_absent"]),
                         (False, False, False, False))


class RoundOneGuestOpsTests(unittest.TestCase):
    """Rows 2, 3 and 7: the job tree's modes, _actions kept for every step and checkout facts at named points."""

    def setUp(self):
        self.root = scratch()
        for path in ("/etc", "/root", "/usr/local/bin", "/sys/fs/cgroup"):
            os.makedirs(self.root + path)
        self.commands, self.owners = [], {}
        self.ops = wsupervisor.GuestOps(supervisor_plan("W02", repository="fixture-owner/checkout-composite"), root=self.root,
                                        run_fn=lambda argv, timeout=60, **kw: self.commands.append(argv),
                                        chown_fn=lambda path, uid, gid: self.owners.__setitem__(path, (uid, gid)))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def mode(self, path):
        return oct(os.stat(path).st_mode & 0o7777)

    def test_job_tree_is_private_and_shim_state_belongs_to_the_worker(self):
        self.ops.prepare_job_disk()
        self.assertEqual(self.mode(self.ops.job), "0o700")
        self.assertEqual(self.mode(self.ops.job + "/double"), "0o700")
        self.assertEqual(self.mode(self.ops.shim_state), "0o700")
        self.assertEqual(self.owners[self.ops.shim_state], (wsupervisor.WORKER_UID, wsupervisor.WORKER_UID))
        self.assertEqual(self.owners[self.ops.job + "/workspace"], (wexec.UID_BASE, wexec.UID_BASE))
        self.assertIn(["/usr/bin/mount", "--bind", "/job/runner", "/gpw"], self.commands)
        with open(self.ops.job + "/wroot/etc/hosts") as handle:
            self.assertEqual(handle.read(), wdomain.HOSTS_TEXT)

    def test_actions_directory_is_recreated_for_each_step(self):
        self.assertTrue(self.ops.ensure_actions_dir())
        self.assertFalse(self.ops.ensure_actions_dir())
        os.rmdir(self.ops.actions)
        self.assertTrue(self.ops.ensure_actions_dir())
        self.assertEqual(self.owners[self.ops.actions], (wsupervisor.WORKER_UID, wsupervisor.WORKER_UID))

    def test_checkout_facts_only_after_the_named_launches(self):
        calls = []
        self.ops.checkout_check = lambda: calls.append(1) or {"checked": True}
        self.ops.plan["checkout_check"] = {"after_launches": [1, 5], "head": "h", "tree": "t"}
        self.assertEqual([self.ops.checkout_after(i) for i in (1, 2, 5)], [{"checked": True}, None,
                                                                          {"checked": True}])
        self.ops.plan.pop("checkout_check")
        self.assertIsNone(self.ops.checkout_after(1))
        self.assertEqual(len(calls), 2)



# ---------------------------------------------------------------------------
# Trial corrections: the issues the first W01-W12 trial and its review found. Each test drives the boundary
# where the fault happened (ISO staging, the host permit, the saved-run CLI, the ledger binding, command-file
# copy-back, transfer bytes, the checkout index) with synthetic inputs only.

def gateway_decisions(recs):
    return next(r for r in recs if r["kind"] == "gateway")["decisions"]


class TrialSeedTests(unittest.TestCase):
    """Issue 1: the helpers keep their execute bit through xorriso -r and the guest's private copy."""

    def test_staged_helpers_survive_the_iso_and_the_private_copy(self):
        root = scratch()
        try:
            seed, iso = root + "/seed", root + "/seed.iso"
            os.mkdir(seed)

            def fake_wenter(target, _scratch):
                with open(target, "wb") as handle:
                    handle.write(b"\x7fELF synthetic")
                return wseed.sha256_file(target)
            facts = wseed.stage_harness(seed, root, build_wenter=fake_wenter)
            self.assertIn("gp-wlaunch", facts)
            subprocess.run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", iso, seed], check=True,
                           timeout=120, capture_output=True, stdin=subprocess.DEVNULL)
            guest = root + "/guest"
            os.makedirs(guest + wsupervisor.SEED)
            subprocess.run(["bsdtar", "-xpf", iso, "-C", guest + wsupervisor.SEED], check=True, timeout=120,
                           capture_output=True, stdin=subprocess.DEVNULL)
            for helper in wsupervisor.HELPERS:
                self.assertEqual(os.stat(f"{guest}{wsupervisor.SEED}/{helper}").st_mode & 0o777, 0o555)
            os.makedirs(guest + "/run")
            ops = wsupervisor.GuestOps(supervisor_plan("W02", repository="fixture-owner/checkout-composite"), root=guest, run_fn=lambda *a, **k: None,
                                       chown_fn=lambda *a: None)
            ops.private_seed()
            for helper in wsupervisor.HELPERS:
                self.assertTrue(os.stat(f"{ops.private}/{helper}").st_mode & 0o100)
            # The old staging: a helper left at the umask's 0644 reaches the guest without any execute bit.
            os.chmod(seed + "/gp-wlaunch", 0o644)
            os.remove(iso)
            subprocess.run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", iso, seed], check=True,
                           timeout=120, capture_output=True, stdin=subprocess.DEVNULL)
            guest = root + "/guest-0644"
            os.makedirs(guest + wsupervisor.SEED)
            os.makedirs(guest + "/run")
            subprocess.run(["bsdtar", "-xpf", iso, "-C", guest + wsupervisor.SEED], check=True, timeout=120,
                           capture_output=True, stdin=subprocess.DEVNULL)
            with self.assertRaises(RuntimeError):
                wsupervisor.GuestOps(supervisor_plan("W02", repository="fixture-owner/checkout-composite"), root=guest, run_fn=lambda *a, **k: None,
                                     chown_fn=lambda *a: None).private_seed()
        finally:
            # bsdtar -p gives the extracted seed the ISO's read-only directory modes.
            for directory, _, _ in os.walk(root):
                os.chmod(directory, 0o700)
            shutil.rmtree(root)


class TrialHostTests(unittest.TestCase):
    """Issues 2 and 4 and Neon 6: the permit needs the decimal disk ceilings; the ledger binds the run."""

    setUp = HostStubTests.setUp
    tearDown = HostStubTests.tearDown
    seed_fn = HostStubTests.seed_fn
    compile_fn = HostStubTests.compile_fn
    start = HostStubTests.start
    ledger = HostStubTests.ledger
    mutate = HostStubTests.mutate

    def host_record(self, result):
        with open(result["run_dir"] + "/host-record.json") as handle:
            return json.load(handle)

    def test_no_permit_without_the_decimal_disk_ceilings(self):
        self.ops.io_limits["wbps"] = "max"
        first = self.start("W01")
        self.assertFalse(first["as_expected"], first)
        self.assertTrue(any(e.startswith("host_io_unproved") for e in first["errors"]), first)
        self.assertEqual(self.host_record(first)["permit"], "withheld")
        root = self.root
        for limits in ({"rbps": "100000000", "wbps": "max"}, {"rbps": str(100 * 1024 * 1024), "wbps": "50000000"},
                       {"rbps": "100000000", "wbps": "0"}, {"rbps": "1e8", "wbps": "50000000"}):
            with self.subTest(limits=limits):
                self.tearDown()
                self.root = root
                self.setUp()
                self.ops.io_limits = dict(limits)
                self.ops.cgroup_values["pids.max"] = "256"
                result = self.start("W01")
                record = self.host_record(result)
                self.assertNotEqual(record["permit"], "sent", record)
                self.assertTrue(any(e.startswith("host_io_unproved") for e in record["errors"]), record)

    def test_reservation_binds_the_run_and_a_failed_preparation_writes_nothing(self):
        def failing_seed(*args):
            raise OSError("seed build failed")
        self.seed_fn = failing_seed
        with self.assertRaises(OSError):
            self.start("W01")
        self.assertEqual([n for n in os.listdir(self.ledger_dir) if n != "lock"], [])
        with self.ledger() as led:
            led.init("rev")
            led.reserve("W01", "rev", AUTH, run_id="a" * 32)
            for bad in ("b" * 32, None):
                with self.subTest(run_id=bad):
                    with self.assertRaises(wledger.LedgerRefused) as caught:
                        led.record_outcome("W01", "not_started", False, {}, run_id=bad, **CLEAN)
                    self.assertEqual(caught.exception.reason, "run_id_mismatch")
            with self.assertRaises(wledger.LedgerRefused):
                led.run_dir("W01", "b" * 32)
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.record_outcome("W01", "not_started", False, {"run_dir": "/x/00-W01-" + "b" * 32},
                                   run_id="a" * 32, **CLEAN)
            self.assertEqual(caught.exception.reason, "run_dir_mismatch")

    def test_integrity_faults_stop_and_semantic_mismatches_continue(self):
        clean = {"errors": []}
        for reasons in (["setup_phases"], ["workspace_unobserved"], ["launch_effects_unrecorded:2"],
                        ["workspace_inconsistent"], ["transfer_bytes:cache_upload"], ["launch_confinement:1"],
                        ["host_io_unproved:wbps"], ["cancel_timing"]):
            with self.subTest(reasons=reasons):
                self.assertTrue(whost.integrity_fault({"reasons": reasons}, clean))
        for reasons in (["legacy_protocol:cache_v1"], ["missing_launch:2"], ["launch_outcome:1"], []):
            with self.subTest(reasons=reasons):
                self.assertFalse(whost.integrity_fault({"reasons": reasons}, clean))
        self.assertTrue(whost.integrity_fault(None, clean))
        self.assertTrue(whost.integrity_fault({"reasons": []}, {"errors": ["drain not joined"]}))


class TrialSavedRunTests(unittest.TestCase):
    """Issue 3: wvalidate's CLI rechecks a saved run from its hex key file and exits by the verdict."""

    setUp = HostStubTests.setUp
    tearDown = HostStubTests.tearDown
    seed_fn = HostStubTests.seed_fn
    compile_fn = HostStubTests.compile_fn
    start = HostStubTests.start
    mutate = HostStubTests.mutate

    def cli(self, *args):
        return subprocess.run([sys.executable, "-IB", os.path.join(HERE, "wvalidate.py"), *args],
                              capture_output=True, timeout=120, stdin=subprocess.DEVNULL)

    def test_cli_exit_codes(self):
        self.ops.cgroup_values["pids.max"] = "512"
        first = self.start("W01")
        self.assertFalse(os.path.exists(first["run_dir"] + "/compile.json"))
        self.assertEqual(self.cli("W01", first["run_dir"]).returncode, 0)
        second = self.start("W02")
        done = self.cli("W02", second["run_dir"])
        self.assertEqual(done.returncode, 0, done.stdout[-2000:])
        self.assertEqual(json.loads(done.stdout)["verdict"], "pass")
        self.assertEqual(self.cli("W03", second["run_dir"]).returncode, 1)
        key = second["run_dir"] + "/run.key.json"
        os.chmod(key, 0o600)
        with open(key, "w") as handle:
            json.dump({"key": "zz"}, handle)
        self.assertEqual(self.cli("W02", second["run_dir"]).returncode, 2)
        self.assertEqual(self.cli("W02", self.root + "/absent").returncode, 2)


class TrialValidatorTests(unittest.TestCase):
    """Issues 2, 5 and 6 and Neon 5, 7, 9: the validator rejects each fact the trial review named."""

    run_case = ValidatorTests.run_case
    find = ValidatorTests.find
    assert_reason = RoundOneValidatorTests.assert_reason

    def test_w01_replay_needs_every_gate(self):
        for mutate in (lambda h: h["checks"].pop("qemu_paused"), lambda h: h["checks"]["vm_check"].update({"pass": 1}),
                       lambda h: h["checks"]["host_cgroup"].update(in_t3build_slice=None),
                       lambda h: h["checks"]["host_parent_io"].update(limits={"rbps": "max", "wbps": "max"}),
                       lambda h: h["checks"].pop("serial_before_permit"),
                       lambda h: h["checks"]["host_cgroup"].update({"pass": True})):
            with self.subTest(mutate=mutate):
                self.assertFalse(self.run_case("W01", host_mutate=mutate)["as_expected"])
        self.assertTrue(self.run_case("W01")["as_expected"])

    def test_command_file_errors_and_final_workspace(self):
        self.assert_reason("W02", "launch_command_files:2", edit_record(
            "launch_end", 2, command_files_copied={"GITHUB_OUTPUT": {"error": "not_regular"}}))
        self.assert_reason("W02", "launch_command_files:3", edit_record("launch_end", 3, command_files_copied=None))
        self.assert_reason("W02", "launch_effects_unrecorded:1",
                           lambda recs: recs[self.find(recs, "launch_end", 1)]["effects"].update(workspace_sha256="d"))
        self.assert_reason("W02", "launch_effects_unrecorded:1",
                           lambda recs: recs[self.find(recs, "launch_end", 1)]["effects"].update(workspace_files=True))

        def workspace_early(recs):
            workspace = recs.pop(self.find(recs, "workspace"))
            recs.insert(self.find(recs, "worker_wait"), workspace)
        self.assert_reason("W02", "workspace_order", workspace_early)
        self.assert_reason("W02", "workspace_inconsistent",
                           lambda recs: recs[self.find(recs, "launch_end", 5)]["effects"].update(workspace_files=9))

    def test_strict_types_and_cancel_clock(self):
        self.assert_reason("W02", "log_budget:1",
                           lambda recs: recs[self.find(recs, "launch_end", 1)]["log"].update(job_dropped=False))
        self.assert_reason("W02", "checkout_unclean:after_checkout", edit_record("checkout_check", 1, untracked=False))
        self.assert_reason("W02", "checkout_unclean:after_checkout",
                           edit_record("checkout_check", 1, index_matches=None))
        for field, value in (("sent_at", None), ("waited", True), ("exec_proved_at", "20")):
            with self.subTest(field=field):
                self.assert_reason("W10", "cancel_timing",
                                   lambda recs: recs[self.find(recs, "worker_wait")]["cancel"].update({field: value}))

        def sent_at_exec(recs):
            facts = recs[self.find(recs, "worker_wait")]["cancel"]
            facts.update(sent_at=facts["exec_proved_at"], waited=3.0)
        self.assert_reason("W10", "cancel_timing", sent_at_exec)
        self.assert_reason("W04", "service_export_incomplete", edit_record("service_export_chunk", size=None))

    def test_job_network_namespace_at_exec(self):
        for change in ({"ns_differs": sorted(wvalidate.UNSHARED)}, {"net_is_job": None}, {"net_is_job": False}):
            with self.subTest(change=change):
                self.assert_reason("W02", "launch_confinement:1",
                                   lambda recs: recs[self.find(recs, "launch_exec", 1)]["confinement"].update(change))

    def test_transferred_bytes_match_the_stored_objects(self):
        def edit(label, which=None, **fields):
            def mutate(recs):
                for d in gateway_decisions(recs):
                    if d["decision"] == label and (which is None or d.get("comp") == which):
                        d.update(fields)
            return mutate

        def extra_block(recs):
            decisions = gateway_decisions(recs)
            at = next(i for i, d in enumerate(decisions) if d.get("comp") == "block")
            decisions.insert(at, dict(decisions[at], sha256="e" * 64, bytes=10))
        controls = [
            ("W04", "transfer_bytes:artifact_upload", edit("blob:put", "block", sha256="0" * 64)),
            ("W04", "transfer_bytes:artifact_upload", edit("blob:put", "block", bytes=133)),
            ("W04", "transfer_bytes:artifact_upload", edit("blob:put", "blocklist", comp="block")),
            ("W04", "transfer_bytes:artifact_upload", edit("blob:put", "blocklist", blob="artifact-2")),
            ("W04", "transfer_bytes:artifact_upload", extra_block),
            ("W04", "transfer_bytes:artifact_upload", drop_decision_comp("blocklist")),
            ("W05", "transfer_bytes:artifact_download", edit("blob:get", bytes=131)),
            ("W06", "transfer_bytes:cache_upload", edit("blob:put", sha256="0" * 64)),
            ("W06", "transfer_bytes:cache_upload", edit("blob:put", bytes="252")),
            ("W06", "transfer_bytes:cache_upload", edit("blob:put", comp="block")),
            ("W07", "transfer_bytes:cache_download", edit("blob:get", sha256="0" * 64)),
            ("W07", "transfer_bytes:cache_download", edit("blob:get", bytes=0)),
            ("W07", "transfer_bytes:cache_download", edit("blob:get", blob="cache-9")),
            ("W08", "transfer_bytes:cache_download", edit("blob:get", blob="cache-2", bytes=269,
                                                          sha256=CACHE_BLOBS[1]["sha256"])),
            ("W08", "transfer_bytes:cache_upload", edit("blob:put", sha256=CACHE_BLOBS[0]["sha256"])),
            ("W08", "transfer_bytes:cache_upload", edit("cache:FinalizeCacheEntryUpload", size=252)),
        ]
        for case_id, reason, mutate in controls:
            with self.subTest(case=case_id, reason=reason):
                self.assert_reason(case_id, reason, mutate)

        def head_beside_failed_get(recs):
            for d in gateway_decisions(recs):
                if d["decision"] == "blob:get":
                    d.update(status=404)
            decisions = gateway_decisions(recs)
            decisions.append(dict(next(d for d in decisions if d["decision"] == "blob:get"), method="HEAD",
                                  status=200))
        for case_id in ("W05", "W07"):
            with self.subTest(case=case_id, head=True):
                result = self.run_case(case_id, head_beside_failed_get)
                self.assertFalse(result["as_expected"])
                self.assertTrue(any(r.startswith("transfer_bytes:") for r in result["reasons"]), result)


def drop_decision_comp(comp):
    def mutate(recs):
        decisions = gateway_decisions(recs)
        decisions[:] = [d for d in decisions if d.get("comp") != comp]
    return mutate


class TrialSupervisorTests(unittest.TestCase):
    """Issues 2 and 5 and Neon 3, 8: bounded phases, no cancel at or past the deadline, nothing after end."""

    def test_cancel_due_at_or_after_the_deadline_is_never_sent(self):
        now = [8.0]
        sent, emitted = [], []

        class Server:
            def launch_started_at(self, index):
                return 8.0

        class Worker:
            def send(self, kind, body):
                sent.append((now[0], kind))
        sup = wsupervisor.Supervisor(None, supervisor_plan("W10"), KEY, KEY, lambda kind, **f: emitted.append(kind),
                                     clock=lambda: now[0])
        sup.server, sup.worker = Server(), Worker()
        sup.cancel_after({"after_launch": 2, "delay_seconds": 3}, 10.0)
        self.assertEqual((sent, emitted, sup.cancel_facts), ([], [], None))
        self.assertTrue(any("deadline" in e for e in sup.errors))

        # Due before the deadline but the clock jumps past it during the wait: rechecked, still no frame.
        sup.errors.clear()
        clock = iter([8.0, 8.0, 10.5, 10.5])
        sup.clock = lambda: next(clock, 10.5)
        sup.cancel_after({"after_launch": 2, "delay_seconds": 1}, 10.0)
        self.assertEqual((sent, emitted, sup.cancel_facts), ([], [], None))

    def test_cancel_evidence_precedes_the_frame(self):
        order = []

        class Server:
            def launch_started_at(self, index):
                return 1.0

        class Worker:
            def send(self, kind, body):
                order.append("frame")
        sup = wsupervisor.Supervisor(None, supervisor_plan("W10"), KEY, KEY, lambda kind, **f: order.append(kind),
                                     clock=lambda: 2.0)
        sup.server, sup.worker = Server(), Worker()
        sup.cancel_after({"after_launch": 2, "delay_seconds": 1}, 10.0)
        self.assertEqual(order, ["worker_cancel_sent", "frame"])
        self.assertEqual(sup.cancel_facts["sent_at"] - sup.cancel_facts["exec_proved_at"],
                         sup.cancel_facts["waited"])

    def test_commands_are_bounded_by_the_phase(self):
        ops = wsupervisor.GuestOps(supervisor_plan("W02", repository="fixture-owner/checkout-composite"), root="", run_fn=lambda argv, timeout=60, **kw: timeout,
                                   chown_fn=lambda *a: None)
        self.assertEqual(ops.run(["/usr/bin/true"], timeout=120), 120)
        ops.phase_deadline = time.monotonic() + 5
        self.assertLessEqual(ops.run(["/usr/bin/true"], timeout=120), 5)
        ops.phase_deadline = time.monotonic() - 1
        with self.assertRaises(wsupervisor.Deadline):
            ops.run(["/usr/bin/true"], timeout=120)

    def test_no_record_after_end(self):
        lines = []
        rec = wsupervisor.Recorder(KEY, RUN_ID, lines.append)
        rec.emit("phase", name="setup")
        rec.emit("end", teardown_verified=True, errors=[])
        rec.emit("launch_start", index=9)
        self.assertEqual((len(lines), rec.dropped), (2, 1))

    def test_worker_send_times_out_when_the_worker_stops_reading(self):
        read_fd, write_fd = os.pipe()
        try:
            proc = wdomain.WorkerProcess.__new__(wdomain.WorkerProcess)
            proc.lock, proc.to_worker, proc.sent = threading.Lock(), write_fd, []
            began = time.monotonic()
            with self.assertRaises(TimeoutError):
                proc.send(wdomain.MESSAGE_JOB, "x" * (1 << 20), timeout=0.5)
            self.assertLess(time.monotonic() - began, 5)
            proc.close_input()
            with self.assertRaises(OSError):
                proc.send(wdomain.MESSAGE_CANCEL, "")
        finally:
            os.close(read_fd)

    def test_host_stderr_drain_stops_without_eof(self):
        read_fd, write_fd = os.pipe()
        try:
            stream = os.fdopen(read_fd, "rb", buffering=0)
            record = {}
            drain = whost.CountDrain(stream, record)
            drain.start()
            os.write(write_fd, b"abc")
            time.sleep(0.4)
            drain.stop.set()
            drain.join(whost.DRAIN_JOIN)
            self.assertFalse(drain.is_alive())
            self.assertEqual(record["launcher_stderr_bytes"], 3)
            stream.close()
        finally:
            os.close(write_fd)


class TrialServerTests(unittest.TestCase):
    """Neon 8: no launch is admitted after the job deadline or once admissions stopped."""

    setUp = ClientServerTests.setUp
    tearDown = ClientServerTests.tearDown
    harness = ClientServerTests.harness

    def test_launch_after_the_job_deadline_is_refused(self):
        h = self.harness()
        h.server.job_deadline = time.monotonic() - 1
        path, _ = self.t.script("true\n")
        code, _, _ = h.run_client("bash", ["-e", path])
        self.assertNotEqual(code, 0)
        self.assertEqual(h.executor.started, [])
        refused = next(r for r in h.records if r["kind"] == "launch_refused")
        self.assertEqual(refused["reason"], "job_deadline")

    def test_no_connection_after_admissions_stop(self):
        h = self.harness()
        h.server.stop_accepting()
        path, _ = self.t.script("true\n")
        code, _, _ = h.run_client("bash", ["-e", path])
        self.assertNotEqual(code, 0)
        self.assertEqual((h.executor.started, h.kinds()), ([], []))


class TrialCheckoutTests(unittest.TestCase):
    """Row 7 (F9): a staged change differs from the frozen index although the worktree matches the index."""

    setUp = RoundOneCheckoutTests.setUp
    tearDown = RoundOneCheckoutTests.tearDown

    def expected_index(self):
        listing = subprocess.run(["/usr/bin/git", "-C", self.repo, "ls-files", "-s"], check=True, timeout=30,
                                 capture_output=True, stdin=subprocess.DEVNULL,
                                 env={"PATH": "/usr/bin", "HOME": self.root}).stdout.decode()
        out = {}
        for line in listing.splitlines():
            meta, path = line.split("\t", 1)
            mode, blob, _ = meta.split()
            out[path] = {"mode": mode, "git_blob": blob}
        return out

    def test_staged_change_is_not_a_clean_checkout(self):
        expect = self.expected_index()
        facts = wgitcheck.check(self.repo, self.token, self.head, self.tree, expect_index=expect)
        self.assertEqual((facts["status_clean"], facts["index_matches"]), (True, True))
        self.assertIsNone(wgitcheck.check(self.repo, self.token, self.head, self.tree)["index_matches"])
        with open(self.repo + "/a.txt", "a") as handle:
            handle.write("staged\n")
        subprocess.run(["/usr/bin/git", "-C", self.repo, "add", "a.txt"], check=True, timeout=30,
                       capture_output=True, stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin", "HOME": self.root})
        facts = wgitcheck.check(self.repo, self.token, self.head, self.tree, expect_index=expect)
        self.assertEqual((facts["status_clean"], facts["index_matches"]), (True, False))
        os.chmod(self.repo + "/a.txt", 0o755)
        subprocess.run(["/usr/bin/git", "-C", self.repo, "-c", "core.fileMode=true", "reset", "-q", "--hard"],
                       check=True, timeout=30, capture_output=True, stdin=subprocess.DEVNULL,
                       env={"PATH": "/usr/bin", "HOME": self.root})
        self.assertTrue(wgitcheck.check(self.repo, self.token, self.head, self.tree,
                                        expect_index=expect)["index_matches"])
        mode_changed = {p: dict(e, mode="100755") if p == "a.txt" else e for p, e in expect.items()}
        self.assertFalse(wgitcheck.check(self.repo, self.token, self.head, self.tree,
                                         expect_index=mode_changed)["index_matches"])

    def test_trusted_setup_passes_the_frozen_entries(self):
        index = wvalidate.checkout_index()
        self.assertEqual(sorted(index), [".github/actions/digest-file/action.yml",
                                         ".github/workflows/checkout-composite.yml", "data/input.txt"])
        self.assertTrue(all(e["mode"] == "100644" and len(e["git_blob"]) == 40 for e in index.values()))



# ---------------------------------------------------------------------------
LIFECYCLE_ACTION = os.path.join(wcompile.SPIKE, "repos", "lifecycle", ".github", "actions", "post-recorder")


class TrialW03LocalEntryTests(unittest.TestCase):
    """W03: the stock Worker passes a local action's entry as WORKSPACE/./.github/actions/<name>/<file>."""

    run_case = ValidatorTests.run_case

    def setUp(self):
        self.t = Tree()
        self.backing = self.t.root + "/backing"
        os.makedirs(self.backing + "/.github/actions/post-recorder")
        self.layout = wiproto.Layout(self.t.runner, self.t.work, self.t.temp, self.t.workspace, self.t.shim,
                                     workspace_backing=self.backing)
        self.pins = wseed.node_pins(CASES["cases"]["W03"])
        self.want = {}
        for launch in CASES["cases"]["W03"]["expected"]["launches"]:
            if launch.get("action") == "local:.github/actions/post-recorder":
                self.want[launch["entry"]] = launch
                shutil.copyfile(os.path.join(LIFECYCLE_ACTION, launch["entry"]),
                                f"{self.backing}/.github/actions/post-recorder/{launch['entry']}")

    def tearDown(self):
        self.t.cleanup()

    def dotted(self, name):
        return f"{self.t.workspace}/./.github/actions/post-recorder/{name}"

    def test_fixture_bytes_match_the_frozen_pins(self):
        self.assertEqual(sorted(self.want), ["main.js", "post.js"])
        for name, launch in self.want.items():
            with open(os.path.join(LIFECYCLE_ACTION, name), "rb") as handle:
                self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), launch["entry_sha256"])
            self.assertIn(launch["entry_sha256"], self.pins)

    def test_recorded_refusal_spelling_is_admitted_with_the_worker_argv(self):
        roots = set()
        for name in ("main.js", "post.js"):
            with self.subTest(name=name):
                argv = [self.layout.node, self.dotted(name)]
                request = self.t.request(argv, mode="node")
                sent = json.loads(json.dumps(request))
                plan = wiproto.decide(request, self.layout, self.pins)
                self.assertEqual(request, sent)
                clean = f"{self.t.workspace}/.github/actions/post-recorder/{name}"
                self.assertEqual(plan["entry_path"], argv[1])
                self.assertEqual(plan["entry_resolved"], clean)
                self.assertEqual(self.layout.read_path(plan["entry_resolved"]),
                                 f"{self.backing}/.github/actions/post-recorder/{name}")
                self.assertEqual(plan["worker_argv"], argv)
                self.assertEqual(plan["workload_argv"], argv)
                self.assertEqual(plan["entry_sha256"], self.want[name]["entry_sha256"])
                self.assertEqual(plan["entry_label"], "local:.github/actions/post-recorder:" + name)
                self.assertEqual((plan["request_id"], plan["digest"]),
                                 (request["request_id"], wiproto.request_digest(sent)))
                # The validator's argument rule: the workload runs exactly the entry the Worker named.
                self.assertTrue(plan["workload_argv"][1] == plan["entry_path"] and
                                plan["worker_argv"][1:] == plan["workload_argv"][1:])
                self.assertTrue(plan["entry_path"].endswith("/" + self.want[name]["entry"]))
                roots.add(wiproto.action_root(plan["entry_path"], self.layout))
        self.assertEqual(roots, {self.t.workspace + "/.github/actions/post-recorder"})

    def test_local_main_and_post_launch_records_pass_the_validator(self):
        self.t.layout = self.layout
        harness = ServerHarness(self.t, pins=self.pins)
        try:
            self.layout.node = harness.client_dir + "/node"
            for name in ("main.js", "post.js"):
                code, _, err = harness.run_client("node", [self.dotted(name)])
                self.assertEqual(code, 0, err)
        finally:
            harness.stop()
            self.assertTrue(harness.assert_stopped)

        starts = [r for r in harness.records if r["kind"] == "launch_start"]
        self.assertEqual([r["stage"] for r in starts], ["main", "post"])
        action = f"{self.t.workspace}/.github/actions/post-recorder"
        self.assertEqual([r["entry_resolved"] for r in starts], [action + "/main.js", action + "/post.js"])

        def insert_launches(records):
            # Only the two local launches came through the socket. Keep their positions in the full W03 job.
            launches = CASES["cases"]["W03"]["expected"]["launches"]
            indices = [i for i, step in enumerate(launches, 1)
                       if step.get("action") == "local:.github/actions/post-recorder"]
            for index, start, plan in zip(indices, starts, harness.executor.started, strict=True):
                group = {r["kind"]: r for r in records if r.get("index") == index}
                group["launch_start"].update({**start, "index": index})
                group["launch_exec"]["argv"] = plan["workload_argv"]
                group["launch_end"]["request_id"] = plan["request_id"]

        result = self.run_case("W03", mutate=insert_launches)
        self.assertTrue(result["as_expected"], result)

    def test_clean_local_entries_still_work_and_group_with_the_dotted_form(self):
        for name in ("main.js", "post.js"):
            clean = f"{self.t.workspace}/.github/actions/post-recorder/{name}"
            plan = wiproto.decide(self.t.request([self.layout.node, clean], mode="node"), self.layout, self.pins)
            self.assertEqual((plan["entry_path"], plan["entry_resolved"], plan["workload_argv"][1]),
                             (clean, clean, clean))
            self.assertEqual(plan["entry_sha256"], self.want[name]["entry_sha256"])
            self.assertEqual(wiproto.action_root(clean, self.layout), wiproto.action_root(self.dotted(name),
                                                                                           self.layout))
        entry, digest = self.t.entry("actions/x/v1/dist/index.js", "console.log(1)\n")
        plan = wiproto.decide(self.t.request([self.layout.node, entry], mode="node"), self.layout, {digest: "x"})
        self.assertEqual((plan["entry_path"], plan["entry_resolved"]), (entry, entry))

    def test_other_dotted_and_unclean_forms_stay_refused(self):
        ws, actions = self.t.workspace, self.layout.actions
        rest = ".github/actions/post-recorder/main.js"
        for path in (f"{ws}/././{rest}", f"{ws}/./../repo/{rest}", f"{ws}/.//{rest}", f"{ws}/./", f"{ws}/.",
                     f"{ws}/./.github/./actions/post-recorder/main.js", f"{ws}/.github/./actions/post-recorder/main.js",
                     f"{ws}/./.github/actions/post-recorder/../post-recorder/main.js", f"{ws}/./{rest}/",
                     f"{ws}-other/./{rest}", f"{actions}/./actions/x/v1/dist/index.js", f"/./{ws[1:]}/{rest}",
                     f"{ws}//{rest}", f"{ws}/../repo/{rest}", "./" + rest):
            with self.subTest(path=path):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(self.t.request([self.layout.node, path], mode="node"), self.layout, self.pins)
                self.assertEqual(caught.exception.reason, "entry_path_invalid")
        self.assertIsNone(wiproto.local_dot_entry(f"{ws}/./", self.layout))
        script, _ = self.t.script("true\n")
        dotted_script = self.t.temp + "/./" + os.path.basename(script)
        for request, reason in ((self.t.request([self.t.shim, "-e", dotted_script]), "script_path_invalid"),
                                (self.t.request([self.layout.node, self.dotted("main.js")], mode="node",
                                                cwd=ws + "/."), "cwd_invalid")):
            with self.subTest(reason=reason):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(request, self.layout, self.pins)
                self.assertEqual(caught.exception.reason, reason)

    def test_dotted_entries_keep_the_file_and_pin_checks(self):
        base = self.backing + "/.github/actions/post-recorder"
        with open(base + "/other.js", "w") as handle:
            handle.write("console.log('unpinned')\n")
        os.symlink(base + "/main.js", base + "/link.js")
        os.mkfifo(base + "/fifo.js")
        os.makedirs(self.backing + "/.github/real")
        shutil.copyfile(base + "/main.js", self.backing + "/.github/real/main.js")
        os.symlink(self.backing + "/.github/real", self.backing + "/.github/linked")
        cases = [(self.dotted("other.js"), "entry_not_pinned"), (self.dotted("link.js"), "file_unreadable"),
                 (self.dotted("fifo.js"), "file_not_regular"), (self.dotted("absent.js"), "file_unreadable"),
                 (f"{self.t.workspace}/./.github/linked/main.js", "file_unreadable")]
        for path, reason in cases:
            with self.subTest(path=path):
                with self.assertRaises(Refused) as caught:
                    wiproto.decide(self.t.request([self.layout.node, path], mode="node"), self.layout, self.pins)
                self.assertEqual(caught.exception.reason, reason)
        # Pins are per case: W02 pins no local entry, so the same bytes are refused there.
        with self.assertRaises(Refused) as caught:
            wiproto.decide(self.t.request([self.layout.node, self.dotted("main.js")], mode="node"), self.layout,
                           wseed.node_pins(CASES["cases"]["W02"]))
        self.assertEqual(caught.exception.reason, "entry_not_pinned")


class TrialW04OriginTests(unittest.TestCase):
    """W04: the seed origins end in a slash; signed URLs and archive URLs must keep one slash before the route."""

    PORT = 18123

    def setUp(self):
        self.calls = []
        self.finalized = {"job": PRODUCER, "finalized": True, "ambiguous": False}

    def gateway(self, public=wseed.WORKLOAD_ORIGIN, worker=wseed.WORKER_ORIGIN, upstream_origin=None):
        upstream_origin = upstream_origin or wsupervisor.double_origin(self.PORT)
        blob = upstream_origin.rstrip("/") + "/blob/"
        responses = {
            "CreateArtifact": {"ok": True, "signed_upload_url": blob + "artifact-1"},
            "GetSignedArtifactURL": {"name": "green", "signed_url": blob + "artifact-1"},
            "CreateCacheEntry": {"ok": True, "signed_upload_url": blob + "cache-2"},
            "GetCacheEntryDownloadURL": {"ok": True, "signed_download_url": blob + "cache-2",
                                         "matched_key": "k"},
            "resolve": {"actions": {"actions/checkout@v4": {
                "tar_url": upstream_origin.rstrip("/") + "/actions-tarball/actions/checkout/" + "b" * 40 + ".tar.gz",
                "zip_url": ""}}},
        }

        def upstream(method, target, headers, body):
            self.calls.append((method, target))
            for key, value in responses.items():
                if target.endswith("/" + key) or (key == "resolve" and "runnerresolve" in target):
                    return 200, {}, json.dumps(value).encode()
            return 201 if method == "PUT" else 200, {}, b"payload" if method == "GET" else b""

        return gateway.Gateway(KEY, RUN, JOB, [], upstream, upstream_origin, public, clock=lambda: 1797150000,
                               readable_jobs=[PRODUCER], artifact_lookup=lambda run, name: self.finalized,
                               worker_origin=worker)

    def twirp(self, gw, service, rpc, body):
        token = gateway.mint_token(KEY, RUN, JOB, 1797120000, 1797206400)
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        status, _, out = gw.handle("workload", "POST", f"/twirp/{service}/{rpc}", headers, json.dumps(body).encode())
        self.assertEqual(status, 200)
        return json.loads(out)

    def signed(self, gw):
        own = {"workflow_run_backend_id": RUN, "workflow_job_run_backend_id": JOB}
        return [
            ("artifact upload", "put", "artifact-1", self.twirp(gw, gateway.ARTIFACT, "CreateArtifact",
                                                                  dict(own, name="green"))["signed_upload_url"]),
            ("artifact download", "get", "artifact-1",
             self.twirp(gw, gateway.ARTIFACT, "GetSignedArtifactURL",
                        dict(own, workflow_job_run_backend_id=PRODUCER, name="green"))["signed_url"]),
            ("cache upload", "put", "cache-2", self.twirp(gw, gateway.CACHE, "CreateCacheEntry",
                                                            {"key": "k", "version": "v"})["signed_upload_url"]),
            ("cache download", "get", "cache-2",
             self.twirp(gw, gateway.CACHE, "GetCacheEntryDownloadURL",
                        {"key": "k", "version": "v", "restore_keys": []})["signed_download_url"]),
        ]

    def test_seed_origins_are_the_trial_values(self):
        self.assertEqual((wseed.WORKLOAD_ORIGIN, wseed.WORKER_ORIGIN),
                         ("http://actions.localhost:8080/", "http://127.0.0.1:8081/"))

    def test_signed_transfer_urls_have_one_slash_with_and_without_trailing_slash(self):
        seen = []
        for public in (wseed.WORKLOAD_ORIGIN, wseed.WORKLOAD_ORIGIN.rstrip("/")):
            for upstream_origin in (wsupervisor.double_origin(self.PORT), wsupervisor.double_origin(self.PORT) + "/"):
                gw = self.gateway(public=public, upstream_origin=upstream_origin)
                urls = self.signed(gw)
                seen.append([u for *_, u in urls])
                for label, op, name, url in urls:
                    with self.subTest(public=public, upstream=upstream_origin, url=label):
                        parts = urllib_parse.urlsplit(url)
                        self.assertEqual(f"{parts.scheme}://{parts.netloc}", "http://actions.localhost:8080")
                        self.assertEqual(parts.path, "/blob/" + name)
                        self.assertNotIn("//blob", url)
                        target = parts.path + "?" + parts.query
                        method = "PUT" if op == "put" else "GET"
                        status, _, _ = gw.handle("workload", method, target, {}, b"x" if op == "put" else b"")
                        self.assertEqual(status, 201 if op == "put" else 200)
                        self.assertEqual(gw.observations()[-1]["decision"], "blob:" + op)
                        self.assertEqual(self.calls[-1], (method, target))
                        # Direction and signature rules are unchanged: the other method is refused.
                        other = "GET" if op == "put" else "PUT"
                        self.assertEqual(gw.handle("workload", other, target, {}, b"")[0], 403)
                        self.assertEqual(gw.handle("workload", method, parts.path + "?sig=" + "0" * 32, {}, b"")[0],
                                         403)
        self.assertEqual(len({json.dumps(s) for s in seen}), 1)

    def test_action_archive_resolves_to_the_worker_listener(self):
        origin = wsupervisor.double_origin(self.PORT)
        workers = (wseed.WORKER_ORIGIN, wseed.WORKER_ORIGIN.rstrip("/"))
        for worker, upstream in product(workers, (origin, origin + "/")):
            with self.subTest(worker=worker, upstream=upstream):
                gw = self.gateway(worker=worker, upstream_origin=upstream)
                status, _, out = gw.handle("worker", "POST", "/actions/build/s/jobs/j/runnerresolve/actions", {},
                                           b"{}")
                self.assertEqual(status, 200)
                url = json.loads(out)["actions"]["actions/checkout@v4"]["tar_url"]
                self.assertEqual(url, "http://127.0.0.1:8081/actions-tarball/actions/checkout/" + "b" * 40 + ".tar.gz")
                path = urllib_parse.urlsplit(url).path
                self.assertEqual(gw.handle("worker", "GET", path, {}, b"")[0], 200)
                self.assertEqual(gw.observations()[-1]["decision"], "worker:action-tarball")
                self.assertEqual(gw.handle("workload", "GET", path, {}, b"")[0], 404)

    def test_foreign_and_malformed_urls_are_still_blanked(self):
        gw = self.gateway()
        archive = wsupervisor.double_origin(self.PORT) + "/blob/cache-4"
        out = json.loads(gw.rewrite_signed_urls(json.dumps({"archive_location": archive}).encode()))
        self.assertEqual(out["archive_location"], "http://actions.localhost:8080/blob/cache-4?sig=" +
                         gateway.blob_signature(KEY, "cache-4", "get"))
        for url in ("http://actions.localhost:8080/blob/artifact-1", "http://evil.example/blob/artifact-1",
                    wsupervisor.double_origin(self.PORT) + "//blob/artifact-1",
                    wsupervisor.double_origin(self.PORT) + "/blob/artifact-1/x", 7):
            with self.subTest(url=url):
                out = json.loads(gw.rewrite_signed_urls(json.dumps({"archive_location": url, "x": 1}).encode()))
                self.assertEqual(out, {"archive_location": "", "x": 1})

    def test_only_bare_origins_are_accepted(self):
        self.assertEqual(gateway.origin_base("http://u"), "http://u")
        self.assertEqual(gateway.origin_base(wseed.WORKLOAD_ORIGIN), "http://actions.localhost:8080")
        for origin in ("http://h//", "http://h/x", "http://h/x/", "http://h?q", "http://h/#f", "ftp://h", "h",
                       "", "/", None, 7, "http://"):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    gateway.origin_base(origin)


class SecondTrialTests(unittest.TestCase):
    """The fresh trial: trial.json names a new ledger and authorization and can change nothing else."""

    setUp = HostStubTests.setUp
    tearDown = HostStubTests.tearDown
    seed_fn = HostStubTests.seed_fn
    compile_fn = HostStubTests.compile_fn
    start = HostStubTests.start
    mutate = HostStubTests.mutate

    def frozen(self):
        with open(wtrial.FROZEN_BUDGET) as handle:
            starts = json.load(handle)["starts"]
        return {"ledger_dir": starts["ledger_dir"], "authorization": starts["authorization"]}

    def test_trial_in_force_is_new_and_keeps_the_frozen_limits(self):
        trial, frozen = wtrial.active(), self.frozen()
        self.assertEqual(trial["closed"][0], frozen)
        self.assertEqual(trial["worker"], "rust")
        for closed in trial["closed"]:
            self.assertNotEqual(trial["authorization"], closed["authorization"])
            self.assertNotEqual(os.path.realpath(trial["ledger_dir"]), os.path.realpath(closed["ledger_dir"]))
        self.assertEqual(os.path.dirname(trial["ledger_dir"]), os.path.dirname(frozen["ledger_dir"]))
        budget = wbudget.effective()
        self.assertEqual((budget["ledger_dir"], budget["authorization"], budget["cap"]),
                         (trial["ledger_dir"], trial["authorization"], 12))
        self.assertEqual(preflight.live_ledger_dir(), trial["ledger_dir"])
        self.assertEqual(wtrial.known_authorizations(),
                         [trial["authorization"]] + [c["authorization"] for c in trial["closed"]])
        with open(wtrial.FROZEN_CASES) as handle:
            raw = json.load(handle)
        bound = wtrial.load_cases()
        self.assertEqual(raw["authorization"], frozen["authorization"])
        self.assertEqual({k: v for k, v in bound.items() if k != "authorization"},
                         {k: v for k, v in raw.items() if k != "authorization"})

    def test_every_reader_of_the_cases_names_the_trial_authorization(self):
        want = wtrial.active()["authorization"]
        self.assertEqual(wcompile.load_cases()["authorization"], want)
        self.assertEqual(wvalidate.load_cases()["authorization"], want)
        self.assertEqual(SeedTests.plan(self, "W02")["authorization"], want)
        # A module that opened the frozen file itself would bind the closed trial's authorization into
        # the ledger, the plan or the verdict while the others name the new one.
        for name in sorted(os.listdir(HERE)):
            if name.endswith(".py") and name not in ("wtrial.py", os.path.basename(__file__)):
                with open(os.path.join(HERE, name)) as handle:
                    self.assertNotIn('"cases.json"', handle.read(), name)

    def overlay_files(self, **changes):
        """A synthetic frozen budget and cases with a matching overlay; changes replace overlay keys."""
        closed = {"ledger_dir": self.root + "/reviews/closed", "authorization": "first-trial"}
        os.makedirs(closed["ledger_dir"], exist_ok=True)
        paths = {name: f"{self.root}/{name}.json" for name in ("budget", "cases", "overlay")}
        with open(paths["budget"], "w") as handle:
            json.dump({"starts": closed}, handle)
        with open(paths["cases"], "w") as handle:
            json.dump({"authorization": closed["authorization"]}, handle)
        overlay = {"overlay_id": "worker-integration.trial", "overlay_revision": 1, "trial": 2, "why": "test",
                   "base": {"budget_sha256": preflight.sha256_file(paths["budget"]),
                            "cases_sha256": preflight.sha256_file(paths["cases"])},
                   "supersedes": dict(closed), "ledger_dir": self.root + "/reviews/second",
                   "authorization": "second-trial"}
        overlay.update(changes)
        with open(paths["overlay"], "w") as handle:
            json.dump({k: v for k, v in overlay.items() if v is not None}, handle)
        return paths, closed

    def test_overlay_can_only_name_a_new_ledger_and_authorization(self):
        paths, closed = self.overlay_files()
        self.assertEqual(wtrial.active(paths["budget"], paths["cases"], paths["overlay"]),
                         {"ledger_dir": self.root + "/reviews/second", "authorization": "second-trial",
                          "closed": [closed], "worker": "stock"})
        paths_rust, _ = self.overlay_files(worker="rust")
        self.assertEqual(wtrial.active(paths_rust["budget"], paths_rust["cases"], paths_rust["overlay"])["worker"],
                         "rust")
        os.symlink(closed["ledger_dir"], self.root + "/reviews/link")
        refused = {
            "a raised cap": {"cap": 24},
            "retries": {"retries": 1},
            "unknown worker": {"worker": "python"},
            "a missing reason": {"why": None},
            "another base": {"base": {"budget_sha256": "0" * 64, "cases_sha256": "0" * 64}},
            "another closed trial": {"supersedes": {"ledger_dir": self.root + "/reviews/other",
                                                    "authorization": "first-trial"}},
            "the closed authorization": {"authorization": "first-trial"},
            "a malformed authorization": {"authorization": "Second Trial"},
            "a missing authorization": {"authorization": 7},
            "the closed ledger": {"ledger_dir": closed["ledger_dir"]},
            "a link to the closed ledger": {"ledger_dir": self.root + "/reviews/link"},
            "an unnormalised path": {"ledger_dir": self.root + "/reviews/x/../closed"},
            "another parent": {"ledger_dir": self.root + "/elsewhere/second"},
            "a relative path": {"ledger_dir": "reviews/second"},
        }
        for label, changes in refused.items():
            with self.subTest(overlay=label):
                paths, _ = self.overlay_files(**changes)
                with self.assertRaises(wtrial.TrialError):
                    wtrial.active(paths["budget"], paths["cases"], paths["overlay"])

    def test_overlay_written_for_other_frozen_cases_is_refused(self):
        paths, _ = self.overlay_files()
        with open(paths["cases"], "w") as handle:
            json.dump({"authorization": "first-trial", "start_cap": 13}, handle)
        with self.assertRaises(wtrial.TrialError):
            wtrial.active(paths["budget"], paths["cases"], paths["overlay"])

    def test_closed_ledger_is_refused_in_both_modes_and_by_the_launcher(self):
        closed = [c["ledger_dir"] for c in wtrial.active()["closed"]]
        self.assertGreaterEqual(len(closed), 2)
        for closed_dir in closed:
            for synthetic in (True, False):
                with self.subTest(closed=os.path.basename(closed_dir), synthetic=synthetic):
                    with self.assertRaises(wledger.LedgerRefused) as caught:
                        wledger.Ledger(closed_dir, CASES, LIVE_LEDGER, synthetic, closed_dirs=closed)
                    self.assertEqual(caught.exception.reason, "ledger_closed")
        os.symlink(closed[0], self.root + "/link")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            wledger.Ledger(self.root + "/link", CASES, LIVE_LEDGER, True, closed_dirs=closed)
        self.assertEqual(caught.exception.reason, "ledger_closed")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            whost.start("W01", ops=self.ops, ledger_dir=closed[0], synthetic=True,
                        preflight_fn=lambda case, directory: {"ok": True, "revision": "rev"})
        self.assertEqual(caught.exception.reason, "ledger_closed")
        self.assertEqual(self.ops.calls, [])
        problems = []
        preflight.check_ledger(self.root + "/link", CASES, "W01", problems)
        self.assertEqual(problems, ["ledger:ledger_closed"])

    def test_rust_runner_archive_contains_only_rust_worker_and_pinned_node(self):
        fake_rust = os.path.join(self.root, "gp-worker")
        with open(fake_rust, "wb") as h:
            h.write(b"\x7fELF-rust-worker")
        fake_node_dir = os.path.join(self.root, "node-src", "node-v24.24.0-linux-x64", "bin")
        os.makedirs(fake_node_dir)
        with open(os.path.join(fake_node_dir, "node"), "wb") as h:
            h.write(b"\x7fELF-node24")
        fake_tarball = os.path.join(self.root, "node.tar.xz")
        subprocess.run(["/usr/bin/tar", "-cJf", fake_tarball, "-C", os.path.join(self.root, "node-src"),
                        "node-v24.24.0-linux-x64"], check=True)
        pins = {"node": {"sha256": wseed.sha256_file(fake_tarball)}}
        out = os.path.join(self.root, "runner.tar.gz")
        facts = wseed.build_rust_runner_archive(
            out, self.root, pins,
            build_rust=lambda _s: (fake_rust, wseed.sha256_file(fake_rust)),
            node_tarball=fake_tarball,
        )
        self.assertEqual(facts["node_tarball_sha256"], pins["node"]["sha256"])
        with tarfile.open(out, "r:gz") as arc:
            names = sorted(arc.getnames())
            self.assertEqual(names, ["bin/Runner.Worker", "externals/node24/bin/node"])
            for member in arc.getmembers():
                self.assertEqual(member.mode, 0o755)
        # Digest mismatch on node tarball is refused.
        with self.assertRaises(wseed.SeedError):
            wseed.build_rust_runner_archive(
                out + ".bad", self.root, {"node": {"sha256": "0" * 64}},
                build_rust=lambda _s: (fake_rust, wseed.sha256_file(fake_rust)),
                node_tarball=fake_tarball,
            )

    def test_ledger_of_this_trial_refuses_the_closed_authorization(self):
        frozen = self.frozen()["authorization"]
        with synthetic_ledger(self.ledger_dir) as led:
            led.init("rev")
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W01", "rev", frozen)
            self.assertEqual(caught.exception.reason, "authorization_mismatch")
        with open(self.ledger_dir + "/ledger.json") as handle:
            self.assertEqual(json.load(handle)["authorization"], wtrial.active()["authorization"])

    def rewrite(self, run_dir, record_authorization, bind_authorization):
        """Rewrite a saved synthetic W02 run as if another authorization had recorded it."""
        with open(run_dir + "/run.key.json") as handle:
            key = bytes.fromhex(json.load(handle)["key"])
        with open(run_dir + "/host-record.json") as handle:
            record = json.load(handle)
        record["authorization"] = record_authorization
        record["reservation"]["authorization"] = record_authorization
        recs = ideal_records(CASES["cases"]["W02"])
        recs[0] = dict(recs[0], authorization=bind_authorization)
        recs[-1] = dict(recs[-1], seconds={"setup": 40.0, "job": 300.0})
        for name, data in (("host-record.json", json.dumps(record).encode()),
                           ("channel.bin", sign(recs, key, record["run_id"]))):
            os.chmod(os.path.join(run_dir, name), 0o600)
            with open(os.path.join(run_dir, name), "wb") as handle:
                handle.write(data)

    def test_saved_run_replays_under_the_authorization_its_host_record_names(self):
        self.ops.cgroup_values["pids.max"] = "512"
        self.start("W01")
        run_dir = self.start("W02")["run_dir"]
        trial, frozen = wtrial.active()["authorization"], self.frozen()["authorization"]
        with open(run_dir + "/host-record.json") as handle:
            self.assertEqual(json.load(handle)["authorization"], trial)
        self.assertEqual(wvalidate.revalidate_run(run_dir, "W02")["verdict"], "pass")
        # A capture of the closed first trial names the frozen authorization in its host record and in the
        # guest's signed binding record, and still replays.
        self.rewrite(run_dir, frozen, frozen)
        verdict = wvalidate.revalidate_run(run_dir, "W02")
        self.assertEqual((verdict["verdict"], verdict["as_expected"]), ("pass", True), verdict)
        # The host record selects the authorization; the signed binding must agree with it.
        self.rewrite(run_dir, frozen, trial)
        self.assertIn("binding_mismatch", wvalidate.revalidate_run(run_dir, "W02")["reasons"])
        self.rewrite(run_dir, trial, frozen)
        self.assertIn("binding_mismatch", wvalidate.revalidate_run(run_dir, "W02")["reasons"])
        for unknown in ("some-other-trial", None):
            with self.subTest(authorization=unknown):
                self.rewrite(run_dir, unknown, frozen)
                with self.assertRaises(wvalidate.SavedRunError):
                    wvalidate.revalidate_run(run_dir, "W02")


if __name__ == "__main__":
    unittest.main(verbosity=1)
