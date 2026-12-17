"""Exercise protected input and output with disposable data and the CLI HTTP fixture."""

import hashlib
import io
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_gp import CLI, TOKEN, LoopbackCase

IDENTITY = {"user": "lab", "scope": "account", "repo_id": None}
LIST = ["actions", "secret", "list", "7"]
ACCOUNT = ["--confirm-account", "lab"]
SET = ["actions", "secret", "set", "7", "dEpLoY", *ACCOUNT, "--value-stdin", "--version"]
DELETE = ["actions", "secret", "delete", "7", "dEpLoY", *ACCOUNT, "--confirm", "--version"]
ENV = ["--environment", "prOd"]
ROW = {
    "name": "DEPLOY",
    "version": 5,
    "created_at": "2026-12-01T08:00:00Z",
    "updated_at": "2026-12-02T08:00:00Z",
    "updated_by": "lab",
}


class SecretCommands(LoopbackCase):
    def setUp(self):
        self.marker = secrets.token_hex(24)
        self.raw = ("  " + self.marker + "\r\nü\t\n").encode()
        self.env = {"GIT_PLATFORM_TOKEN": TOKEN, **self.environment, "PYTHONUTF8": "1"}

    def run_cli(
        self,
        args,
        reply=None,
        *,
        status=200,
        code=0,
        machine=False,
        raw=None,
        identity=IDENTITY,
        calls=2,
    ):
        self.server.calls = []
        self.server.preview = identity
        self.server.followups = []
        self.server.status = status
        self.server.body = json.dumps(reply).encode()
        self.server.missing = 0
        command = [sys.executable, "-B", str(CLI)]
        if machine:
            command.append("--json")
        value = self.raw if raw is None else raw
        result = subprocess.run(
            command + args, input=value, capture_output=True, timeout=6, env=self.env
        )
        output = result.stdout + result.stderr
        for needle in (self.marker, TOKEN, hashlib.sha256(value).hexdigest(), "Traceback"):
            self.assertFalse(needle.encode() in output, "Protected output check failed")
        self.assertEqual(result.returncode, code)
        self.assertEqual(len(self.server.calls), calls)
        if code:
            self.assertFalse(result.stdout)
        return result.stdout.decode(), result.stderr.decode()

    def test_scope_metadata_and_receipts(self):
        for options, scope, suffix in (
            ([], {}, ""),
            (ENV, {"environment": "Prod", "version": 9}, "/environments/prOd"),
        ):
            root = "/api/v1/repos/7/actions" + suffix + "/secrets"
            listing = dict(scope, items=[ROW])
            for machine in (True, False):
                out, _ = self.run_cli(
                    LIST + options, listing, machine=machine, identity=None, calls=1
                )
                self.assertEqual(self.server.calls[0][:3], ("GET", root, {}))
                if machine:
                    self.assertTrue(json.loads(out) == listing)
                else:
                    for part in (
                        "DEPLOY",
                        "version 5",
                        "lab",
                        ROW["created_at"],
                        ROW["updated_at"],
                    ):
                        self.assertTrue(part in out)
                for verb, receipt, tail in (
                    (SET, dict(scope, name="DEPLOY", version=9), ""),
                    (DELETE, dict(scope, name="DEPLOY", deleted=True), "/delete"),
                ):
                    out, err = self.run_cli([*verb, "4", *options], receipt, machine=machine)
                    identity, write = self.server.calls
                    self.assertEqual(identity[:3], ("GET", "/api/v1/account/identity", {}))
                    self.assertEqual(write[:3], ("POST", root + "/dEpLoY" + tail, {}))
                    self.assertTrue(write[3]["Authorization"] == "Bearer " + TOKEN)
                    request_id = write[4]["request_id"]
                    self.assertEqual(uuid.UUID(request_id).version, 4)
                    expected = dict(request_id=request_id, version="4")
                    if verb == SET:
                        expected["value"] = self.raw.decode()
                    self.assertTrue(write[4] == expected)
                    if machine:
                        self.assertTrue(json.loads(out) == receipt)
                        self.assertEqual(set(json.loads(err)), {"warning", "request_id"})
                    else:
                        self.assertTrue("Receipt" in out)
                    for part in (request_id, self.origin, "lab", "repository 7", "dEpLoY", "4"):
                        self.assertTrue(part in err)
                    if options:
                        self.assertTrue("waiting for approval" in err and "Prod" in out)

    def test_reject_entire_response_before_display(self):
        for machine in (True, False):
            for row in (
                ROW,
                dict(ROW, name="deploy"),
                dict(ROW, value=self.marker),
                dict(ROW, version=True),
                dict(ROW, version=10),
                dict(ROW, updated_by="a b"),
                dict(ROW, created_at="2026-12-03T08:00:00Z"),
                dict(ROW, updated_at="invalid"),
            ):
                rows = [ROW, row] if row is ROW else [row]
                self.run_cli(
                    LIST + ENV,
                    dict(items=rows, environment="Prod", version=9),
                    machine=machine,
                    identity=None,
                    calls=1,
                    code=3,
                )
            for reply in (
                dict(items=[], environment="other", version=1),
                dict(items=[], environment="Prod", version=False),
                dict(items=[], environment="Prod", version=1, value=self.marker),
                dict(items=[]),
            ):
                self.run_cli(LIST + ENV, reply, machine=machine, identity=None, calls=1, code=3)
            for args, reply in (
                (SET, dict(name="OTHER", version=9)),
                (SET, dict(name="DEPLOY", version=4)),
                (SET, dict(name="DEPLOY", version=9, value=self.marker)),
                (DELETE, dict(name="DEPLOY", deleted=1)),
                (DELETE, dict(name="DEPLOY", deleted=True, version=5)),
                (DELETE, dict(name="DEPLOY", deleted=True, digest=self.marker)),
            ):
                _, err = self.run_cli([*args, "4"], reply, machine=machine, code=3)
                self.assertTrue("Outcome unknown" in err)

    def test_no_automatic_retry_and_fixed_errors(self):
        for machine in (True, False):
            for args in (SET, DELETE):
                _, err = self.run_cli([*args, "4", *ENV], status=None, machine=machine, code=3)
                request_id = self.server.calls[-1][-1]["request_id"]
                for part in ("--request-id " + request_id, "case", "version"):
                    self.assertTrue(part in err)
                if args == SET:
                    self.assertTrue("original bytes" in err)
                retry = [*args, "4", *ENV, "--request-id", request_id]
                for status, error in (
                    (307, "redirect"),
                    (403, "forbidden"),
                    (401, "invalid_credentials"),
                    (409, "request_id_conflict"),
                    (400, "unexpected_" + self.marker),
                ):
                    _, err = self.run_cli(
                        retry,
                        dict(code=error, detail=self.marker),
                        machine=machine,
                        status=status,
                        code=1,
                    )
                    self.assertTrue("Outcome unknown" in err)
                    self.assertEqual(self.server.calls[-1][-1]["request_id"], request_id)
                reply = dict(environment="Prod", name="DEPLOY", version=8)
                if args == DELETE:
                    reply["deleted"] = True
                self.run_cli(retry, reply, machine=machine)
                self.assertEqual(self.server.calls[-1][-1]["request_id"], request_id)

    def test_identity_refusal_before_replay_leaves_the_original_outcome_unknown(self):
        request_id = str(uuid.uuid4())
        for machine in (True, False):
            for operation in (SET, DELETE):
                for scope in ([], ENV):
                    args = [*operation, "7", *scope]
                    failure = dict(code="invalid_credentials", detail=self.marker)
                    _, first = self.run_cli(
                        args, failure, status=401, machine=machine, identity=None, code=1, calls=1
                    )
                    self.assertNotIn("Outcome unknown", first)
                    _, retry = self.run_cli(
                        [*args, "--request-id", request_id],
                        failure,
                        status=401,
                        machine=machine,
                        identity=None,
                        code=1,
                        calls=1,
                    )
                    self.assertEqual(self.server.calls[0][:2], ("GET", "/api/v1/account/identity"))
                    self.assertIn("Outcome unknown", retry)
                    self.assertIn("--request-id " + request_id, retry)
                    self.assertEqual("original bytes" in retry, operation == SET)
                    if machine:
                        self.assertEqual(json.loads(retry)["request_id"], request_id)

    def test_protected_input_boundaries(self):
        for raw in (b"", b"\xff", b"x\0y", b"x" * 49153):
            self.run_cli([*SET, "0"], raw=raw, code=2, calls=1)
        for raw in (b" ", "ü".encode() * 24576):
            self.run_cli([*SET, "0"], dict(name="DEPLOY", version=1), raw=raw)
            self.assertTrue(self.server.calls[-1][-1]["value"].encode() == raw)

    def test_terminal_and_stalled_pipe_do_not_submit(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            import gp

        def stall(limit):
            self.assertEqual(limit, 49153)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            self.assertTrue(0 < remaining <= 15)
            raise TimeoutError

        for terminal, code in ((True, 2), (False, 3)):
            self.server.calls = []
            self.server.preview = IDENTITY
            self.server.followups = []
            self.server.status = 200
            self.server.body = b"{}"
            self.server.missing = 0
            stream = io.TextIOWrapper(io.BytesIO())
            out, err = io.StringIO(), io.StringIO()
            with (
                patch.dict(os.environ, self.env, clear=True),
                patch.object(sys, "stdin", stream),
                patch.object(stream, "isatty", return_value=terminal),
                patch.object(stream.buffer, "read", side_effect=stall) as read,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(gp.main([*SET, "0"]), code)
            self.assertEqual(read.call_count, int(not terminal))
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            self.assertEqual(len(self.server.calls), 1)
            self.assertFalse(out.getvalue())

    def test_local_refusals_and_identity_leave_input_unread(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            import gp

        def refuse(args, calls=0, code=2):
            self.server.calls = []
            self.server.status = 200
            self.server.body = json.dumps(self.identity).encode()
            self.server.preview = None
            self.server.followups = []
            self.server.missing = 0
            stream = io.TextIOWrapper(io.BytesIO(self.raw))
            out, err = io.StringIO(), io.StringIO()
            with (
                patch.dict(os.environ, self.env, clear=True),
                patch.object(sys, "stdin", stream),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(gp.main(args), code)
            self.assertEqual(stream.buffer.tell(), 0)
            self.assertFalse(out.getvalue() or self.marker in err.getvalue())
            self.assertEqual(len(self.server.calls), calls)

        self.identity = IDENTITY
        for args in (
            [*SET, "0", *ENV],
            [*DELETE, "0"],
            [*SET, "01"],
            [*SET, str(2**63)],
            [*SET, "0", "--environment", ".."],
            [*SET, "0", "--request-id", "bad"],
            [*SET, "0", "--value-stdin"],
            [*SET, "0", "--confirm-account", "lab"],
            [*SET, "0", "--file", "invalid"],
            [*SET, "0", "--value", "invalid"],
            [*SET, "0", "--sha256", "invalid"],
            [*SET, "0", "invalid"],
            [*SET[:5], "--value-stdin", "--version", "0"],
            [*SET[:7], "--version", "0"],
            [*DELETE[:7], "--version", "1"],
            [*SET[:4], "github_x", *SET[5:], "0"],
            ["--anonymous", *SET, "0"],
        ):
            refuse(args)
        with patch.dict(self.env, GIT_PLATFORM_URL="http://example.org"):
            refuse([*SET, "0"])
        for prefix in ("run_", "spc_", "pkg_"):
            with patch.dict(self.env, GIT_PLATFORM_TOKEN=prefix + "x" * 43):
                refuse([*SET, "0"])
        for self.identity in (
            dict(IDENTITY, user="alex"),
            dict(IDENTITY, scope="write", repo_id=7),
            dict(IDENTITY, scope="read", repo_id=7),
        ):
            refuse([*SET, "0"], 1)
            refuse([*DELETE, "1"], 1)
        self.identity = dict(IDENTITY, scope="account", repo_id=7)
        refuse([*SET, "0"], 1, 3)
        self.identity = IDENTITY
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / ".config/git-platform"
            directory.mkdir(parents=True, mode=0o700)
            config = directory / "accounts.json"
            accounts = {"WORK": {"origin": self.origin, "user": "lab"}}
            config.write_text(json.dumps(dict(version=1, accounts=accounts, bindings={})))
            config.chmod(0o600)
            with patch.dict(self.env, HOME=home, GIT_PLATFORM_TOKEN_WORK=TOKEN):
                args = ["--account", "WORK", *SET, "0"]
                refuse(["alex" if a == "lab" else a for a in args], 1)
                self.identity = dict(IDENTITY, user="alex")
                refuse(args, 1)
                self.identity = IDENTITY
                self.run_cli(args, dict(name="DEPLOY", version=1))
