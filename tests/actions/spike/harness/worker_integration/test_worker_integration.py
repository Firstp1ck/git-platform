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
import wserver  # noqa: E402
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

    def cancel(self, name):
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
    def __init__(self, tree, pins=None, detach_grace=10.0):
        self.tree = tree
        self.records = []
        self.executor = ScriptedExecutor()
        self.sock = tree.root + "/wlaunch.sock"
        self.server = wserver.LaunchServer(self.sock, tree.layout, pins or {}, self.executor,
                                           lambda kind, **f: self.records.append(dict(f, kind=kind)),
                                           step_seconds=30, detach_grace=detach_grace)
        self.server.start()
        self.client_dir = tree.root + "/client"
        os.makedirs(self.client_dir + "/state")
        shutil.copy(os.path.join(HERE, "gp-wlaunch"), self.client_dir + "/gp-wlaunch")
        for name in ("bash", "node"):
            os.symlink("gp-wlaunch", f"{self.client_dir}/{name}")
        self.write_config()

    def write_config(self, **extra):
        with open(self.client_dir + "/gp-wlaunch.json", "w") as handle:
            json.dump(dict({"socket": self.sock, "state_dir": self.client_dir + "/state"}, **extra), handle)

    def kinds(self):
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


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def upstream(method, target, headers, body):
            self.calls.append((method, target))
            if "GetSignedArtifactURL" in target:
                return 200, {}, json.dumps({"signed_url": "http://actions.localhost:9000/blob/artifact-1?sig=m0"}).encode()
            return 200, {}, b"{}"

        self.gw = gateway.Gateway(KEY, RUN, JOB, ["fixture-owner/checkout-composite"], upstream,
                                  "http://actions.localhost:9000", "http://actions.localhost:8080",
                                  clock=lambda: 1797150000)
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
        self.assertEqual(self.twirp("ListArtifacts", other_job, self.token)[0], 200)
        self.assertEqual(self.twirp("CreateArtifact", other_job, self.token)[0], 403)
        foreign = dict(own, workflow_run_backend_id="foreign")
        self.assertEqual(self.twirp("ListArtifacts", foreign, self.token)[0], 403)
        self.assertEqual(self.twirp("DeleteArtifact", own, self.token)[0], 404)
        labels = [d["decision"] for d in self.gw.observations()]
        self.assertEqual(labels, ["artifact:CreateArtifact", "artifact:ListArtifacts", "denied:artifact_scope",
                                  "denied:artifact_scope", "denied:rpc"])
        self.assertEqual(len(self.calls), 2)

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
        try:
            for case in ("W02", "W09", "W12"):
                record = wcompile.compile_case(case, f"{out}/{case}", KEY)
                self.assertTrue(record["admitted"], record)
                with open(f"{out}/{case}/job.json") as handle:
                    message = json.load(handle)
                token = message["variables"]["system.github.token"]["value"]
                self.assertEqual(gateway.verify_token(KEY, token, 1797150000), (record["run_backend"], record["job_backend"]))
                self.assertEqual(message["resources"]["endpoints"][0]["data"]["ResultsServiceUrl"], wcompile.WORKLOAD_ORIGIN)
                self.assertEqual("actions_uses_cache_service_v2" in message["variables"], case != "W09")
        finally:
            shutil.rmtree(out)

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
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = scratch()
        self.ledger = wledger.Ledger(self.dir, CASES)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_order_cap_and_no_retries(self):
        with self.ledger as led:
            led.init("rev")
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W02", "rev")
            self.assertEqual(caught.exception.reason, "out_of_order")
            self.assertEqual(led.reserve("W01", "rev"), "reserved")
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W02", "rev")
            self.assertEqual(caught.exception.reason, "outcome_missing")
            led.record_outcome("W01", "not_started", False, {})
            with self.assertRaises(wledger.LedgerRefused):
                led.record_outcome("W01", "pass", False, {})
            for case in CASES["order"][1:]:
                self.assertEqual(led.reserve(case, "rev"), "reserved")
                led.record_outcome(case, "pass", False, {})
            self.assertIsNone(led.next_case())
            with self.assertRaises(wledger.LedgerRefused) as caught:
                led.reserve("W01", "rev")
            self.assertEqual(caught.exception.reason, "sequence_complete")
        reserves = [n for n in os.listdir(self.dir) if n.endswith("-reserve.json")]
        self.assertEqual(len(reserves), 12)

    def test_dependency_skip_consumes_no_start(self):
        with self.ledger as led:
            led.init("rev")
            for case in ("W01", "W02", "W03"):
                led.reserve(case, "rev")
                led.record_outcome(case, "pass", False, {})
            led.reserve("W04", "rev")
            led.record_outcome("W04", "rejected", False, {})
            self.assertEqual(led.reserve("W05", "rev"), "skipped")
            self.assertEqual(led.next_case(), "W06")
            _, reserved, _, skipped = led.state()
            self.assertEqual((len(reserved), sorted(skipped)), (4, ["W05"]))

    def test_stop_and_unreadable_entries(self):
        with self.ledger as led:
            led.init("rev")
            led.reserve("W01", "rev")
            led.record_outcome("W01", "unknown", True, {"why": "teardown uncertain"})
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
            other = wledger.Ledger(self.dir, CASES)
            with self.assertRaises(wledger.LedgerRefused) as caught:
                other.__enter__()
            self.assertEqual(caught.exception.reason, "ledger_locked")
        with self.assertRaises(wledger.LedgerRefused) as caught:
            wledger.Ledger(self.dir, CASES).reserve("W01", "rev")
        self.assertEqual(caught.exception.reason, "ledger_not_locked")


class PreflightTests(unittest.TestCase):
    def test_frozen_set_and_pins_verify(self):
        problems = []
        preflight.check_frozen(problems)
        self.assertEqual(problems, [])

    def test_refuses_without_launcher_even_when_approved(self):
        ledger_dir = scratch()
        try:
            _, head = preflight.git("rev-parse", "HEAD")
            with open(ledger_dir + "/approval.json", "w") as handle:
                json.dump({"authorization": CASES["authorization"], "revision": head.strip()}, handle)
            result = preflight.preflight("W01", ledger_dir)
            self.assertFalse(result["ok"])
            self.assertIn("launcher_not_implemented", result["problems"])
            self.assertNotIn("approval_revision_mismatch", result["problems"])
            result = preflight.preflight("W02", ledger_dir)
            self.assertIn("out_of_order:next_is:W01", result["problems"])
            with open(ledger_dir + "/approval.json", "w") as handle:
                json.dump({"authorization": CASES["authorization"], "revision": "0" * 40}, handle)
            self.assertIn("approval_revision_mismatch", preflight.preflight("W01", ledger_dir)["problems"])
        finally:
            shutil.rmtree(ledger_dir)


# ---------------------------------------------------------------------------
SIGNALS = {"SIGINT": 2, "SIGTERM": 15}


def ideal_records(case):
    """What a correct run of the case would record, derived from its expectation only."""
    exp = case["expected"]
    out = []
    for i, launch in enumerate(exp["launches"]):
        index = i + 1
        if exp.get("observed_launches") is not None and i >= exp["observed_launches"]:
            break
        start = {"kind": "launch_start", "index": index, "launch_kind": launch["kind"]}
        if launch["kind"] == "shell":
            start.update(template=launch["template"], script_sha256=launch["script_sha256"])
        else:
            start.update(entry_sha256=launch["entry_sha256"])
        out.append(start)
        outcome = launch["outcome"]
        first = outcome["any_of"][0] if "any_of" in outcome else outcome
        if outcome.get("initiated") == "cancel":
            out.append({"kind": "launch_cancel", "index": index, "source": "client", "signal": "SIGINT"})
        end = {"kind": "launch_end", "index": index}
        if "exited" in first:
            end.update(outcome="exited", code=first["exited"])
        else:
            end.update(outcome="signaled", signal=SIGNALS[first["signaled"]])
        files = exp.get("command_files", {}).get(str(index))
        if files:
            end["command_files_copied"] = files
        out.append(end)
    out.append({"kind": "workspace", "files": dict(exp.get("workspace_after", {}).get("present", {}))})
    out.append({"kind": "gateway", "decisions": [{"decision": d} for d in exp.get("gateway", {}).get("required", [])]})
    if "service_state_after" in exp:
        out.append({"kind": "service_state", "summary": json.loads(json.dumps(exp["service_state_after"]))})
    out.append({"kind": "worker_result", "result": exp["job_result"]})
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


class ValidatorTests(unittest.TestCase):
    """Positive and negative controls over signed records derived from the frozen expectations."""

    def run_case(self, case_id, mutate=None, key=KEY, extra_bytes=b""):
        case = CASES["cases"][case_id]
        recs = ideal_records(case)
        if mutate:
            mutate(recs)
        data = sign(recs, key) + extra_bytes if case.get("permit") != "withhold" else b""
        verified, problems = records.verify(data, KEY, "0" * 32) if data else ([], [])
        return wvalidate.validate(case, verified, problems)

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
            ("W03", "launch_outcome:4"): edit(4, "launch_end", code=0),
            ("W02", "command_file:2:GITHUB_OUTPUT"): edit(2, "launch_end", command_files_copied={}),
            ("W10", "launch_outcome:2"): lambda recs: recs.remove(next(r for r in recs if r["kind"] == "launch_cancel")),
            ("W02", "unexpected_launch:6"): lambda recs: recs.insert(-4, {"kind": "launch_start", "index": 6,
                                                                          "launch_kind": "shell"}),
            ("W02", "teardown_unverified"): lambda recs: recs[-1].update(teardown_verified=False),
            ("W02", "job_result_mismatch"): lambda recs: next(r for r in recs if r["kind"] == "worker_result").update(
                result="failure"),
            ("W02", "workspace:composite-copy.txt"): lambda recs: next(
                r for r in recs if r["kind"] == "workspace")["files"].pop("composite-copy.txt"),
            ("W10", "workspace_present:unexpected"): lambda recs: next(
                r for r in recs if r["kind"] == "workspace")["files"].update(unexpected={"size": 1, "sha256": "x"}),
            ("W02", "gateway_missing:git:upload-pack"): lambda recs: next(
                r for r in recs if r["kind"] == "gateway")["decisions"].pop(),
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

    def test_bad_key_and_started_withheld_case(self):
        result = self.run_case("W02", key=b"z" * 32)
        self.assertTrue(any(r.startswith("channel:bad_hmac") for r in result["reasons"]))
        case = CASES["cases"]["W01"]
        result = wvalidate.validate(case, [], [], console_bytes=10)
        self.assertEqual(result["verdict"], "started")
        self.assertFalse(result["as_expected"])


# ---------------------------------------------------------------------------
@unittest.skipUnless(wjail.abi_version() >= 1, "Landlock not available on this kernel")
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
