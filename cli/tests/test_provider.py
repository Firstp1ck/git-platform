"""Review requests against a synthetic Git host and an isolated provider."""

import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from test_advice import CASES, PREVIEW, command, compact, digest
from test_gp import ROOT, TOKEN, LoopbackCase

WARNINGS = CASES["warnings"]
EXAMPLE = CASES["providers"]["openai-api"]["response"]
KEY = "test-only-secret"


def response(*parts):
    message = dict(
        EXAMPLE["output"][1], content=[dict(type="output_text", text=value) for value in parts]
    )
    return dict(EXAMPLE, output=[message])


class ProviderTests(LoopbackCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.folder / "answer"

    def test_loopback_tls_examples_and_every_failure(self):
        # Reuse the acceptance receiver and network guard with a synthetic Git host.
        with patch.object(sys, "path", [str(ROOT / "tests"), *sys.path]):
            from advice_provider import certificate, exercise_provider

            env = dict(
                HOME=str(self.folder),
                PATH=os.defpath,
                GIT_PLATFORM_URL=self.origin,
                GIT_PLATFORM_TOKEN=TOKEN,
                SSL_CERT_FILE=str(self.folder / "service.pem"),
                PYTHONIOENCODING="ascii",
            )
            context = certificate(self.folder, env)
            for route in CASES["providers"]:
                with self.subTest(route=route):
                    preview = dict(PREVIEW, route=route)
                    self.server.calls = []
                    self.server.preview = None
                    self.server.status = 200
                    self.server.body = json.dumps(preview).encode()
                    self.server.followups = []
                    self.server.missing = 0
                    disclosure = [WARNINGS["api"]]
                    if route == "google-api":
                        disclosure.append(WARNINGS[route])
                    exercise_provider(
                        context,
                        env,
                        CASES,
                        preview,
                        digest(self.origin, preview),
                        command("run", route)[2:],
                        disclosure,
                    )
                    expected = 1 + sum(case["route"] == route for case in CASES["failures"])
                    self.assertEqual(len(self.server.calls), expected)

    def run_local(
        self,
        mode,
        reply=None,
        *,
        code=0,
        posts=1,
        machine=True,
        output=None,
        key=KEY,
        route="openai-api",
    ):
        preview = dict(PREVIEW, route=route)
        path = self.folder / "requests"
        path.write_bytes(b"")
        raw = reply if isinstance(reply, bytes) else compact(reply or EXAMPLE).encode()
        (self.folder / "reply").write_bytes(raw)
        args = [
            *command("run", route),
            "--confirm",
            digest(self.origin, preview),
            "--output",
            output or self.output,
        ]
        with patch("test_gp.CLI", str(Path(__file__).resolve())):
            result = self.invoke(
                [mode, self.folder, *args],
                preview,
                exit_code=code,
                machine=machine,
                calls=1,
                OPENAI_API_KEY=key,
                GEMINI_API_KEY=key,
                ANTHROPIC_API_KEY=key,
            )
        self.assertEqual(path.read_bytes(), b"P" * posts)
        self.assertNotIn(KEY, result.stderr + result.stdout)
        self.assertNotIn("private diagnostic", result.stderr)
        return result

    def test_credentials_and_file_errors_before_disclosure(self):
        for key in (None, "", "two words", "x" * 4097, "bad\r\nheader", "雪"):
            out = self.run_local("ok", key=key, posts=0, code=2)
            self.assertEqual(json.loads(out.stderr)["code"], "usage")
            self.assertFalse(self.output.exists())
        self.output.write_bytes(b"earlier")
        alias = self.folder / "alias"
        alias.symlink_to(self.folder)
        leaf = self.folder / "symlink"
        leaf.symlink_to(self.folder / "absent")
        shared = self.folder / "shared"
        shared.mkdir()
        shared.chmod(0o770)
        for path in (
            self.output,
            leaf,
            alias / "new",
            shared / "new",
            self.folder,
            self.folder / "missing" / "out",
        ):
            out = self.run_local("ok", output=path, posts=0, code=2)
            self.assertEqual(json.loads(out.stderr)["code"], "usage")
        self.assertEqual(self.output.read_bytes(), b"earlier")
        self.assertFalse((self.folder / "new").exists())

    def test_answer_bytes_and_safe_human_output(self):
        first = "雪\x1b[2J\u202e\r\n"
        last = "a" * 16001
        result = self.run_local("ok", response(first, last), machine=False)
        self.assertEqual(self.output.read_bytes(), (first + last).encode())
        self.assertIn("16,000", result.stderr)
        self.assertIn("\\u001b", result.stdout)
        self.assertNotIn("\x1b", result.stdout)
        self.assertNotIn(WARNINGS["charged"], result.stderr)
        self.run_local("ok", posts=0, code=2)

    def test_invalid_provider_metadata_and_output(self):
        raw = compact(EXAMPLE).encode()
        for index, reply in enumerate(
            (
                *(
                    raw.replace(b"1.0", bad)
                    for bad in (b"NaN", b"Infinity", b"-Infinity", b"1e500", b"9" * 400)
                ),
                b"\xff",
                b"{",
                b"[" * 5000,
                raw + b" " * (1024 * 1024),
                response(" "),
                response(None),
                response("a\0b"),
                dict(EXAMPLE, output=EXAMPLE["output"] * 2),
                dict(EXAMPLE, output=[*EXAMPLE["output"], dict(type="function_call")]),
            )
        ):
            file = self.folder / str(index)
            out = self.run_local("ok", reply, code=3, output=file)
            self.assertEqual(json.loads(out.stderr.splitlines()[-1])["code"], "invalid_response")
            self.assertIn(WARNINGS["charged"], out.stderr)
            self.assertLess(len(out.stderr), 1000)
            self.assertEqual(file.read_bytes(), b"")

    def test_reject_blocked_mixed_or_ambiguous_answers(self):
        google = CASES["providers"]["google-api"]["response"]
        candidate = google["candidates"][0]
        anthropic = CASES["providers"]["anthropic-api"]["response"]
        for index, (route, data) in enumerate(
            (
                ("google-api", dict(google, candidates=[candidate, candidate])),
                ("google-api", dict(google, promptFeedback={"blockReason": "SAFETY"})),
                (
                    "google-api",
                    dict(
                        candidates=[
                            dict(
                                candidate,
                                content=dict(
                                    role="model", parts=[dict(text="answer", functionCall={})]
                                ),
                            )
                        ]
                    ),
                ),
                (
                    "anthropic-api",
                    dict(anthropic, content=[*anthropic["content"], dict(type="tool_use")]),
                ),
            )
        ):
            out = self.run_local("ok", data, route=route, code=3, output=self.folder / str(index))
            self.assertEqual(json.loads(out.stderr.splitlines()[-1])["code"], "invalid_response")

    def test_failures_do_not_retry_or_erase_the_reservation(self):
        for mode, code in (
            ("timeout", "provider_unavailable"),
            ("connect", "provider_unavailable"),
            ("lost", "provider_unavailable"),
            ("redirect", "provider_unavailable"),
            ("conflict", "invalid_response"),
            ("truncated", "invalid_response"),
            ("fsync", "output_failed"),
            ("stdout", "output_failed"),
        ):
            with self.subTest(mode=mode):
                file = self.folder / mode
                out = self.run_local(mode, code=3, posts=int(mode != "connect"), output=file)
                warnings, error = out.stderr.rstrip().rsplit("\n", 1)
                self.assertIn(WARNINGS["charged"], warnings)
                self.assertEqual(json.loads(error)["code"], code)
                if mode == "fsync":
                    self.assertIn("partial", error)
                self.assertEqual(
                    file.read_bytes(), b"Check the wording." if mode in ("fsync", "stdout") else b""
                )
                self.run_local("ok", output=file, posts=0, code=2)


def isolated_client():
    # Inject transport and local storage faults only in a disposable process.
    import http.client
    import io

    sys.path.insert(0, str(ROOT / "cli"))
    import gp

    args = sys.argv[1:]
    machine = args[0] == "--json"
    if machine:
        args.pop(0)
    mode = args.pop(0)
    folder = Path(args.pop(0))
    data = (folder / "reply").read_bytes()

    def audit(event, values):
        if event in ("socket.getaddrinfo", "socket.connect"):
            address = values[0] if event == "socket.getaddrinfo" else values[1][0]
            if address != "127.0.0.1":
                raise AssertionError("Unexpected external connection")

    sys.addaudithook(audit)

    class Service:
        def __init__(self, host, timeout, context):
            assert timeout == 300
            self.sock = None

        def connect(self):
            if mode == "connect":
                time.sleep(3)
            self.sock = True

        def request(self, method, path, body, headers):
            assert method == "POST"
            with (folder / "requests").open("ab") as log:
                log.write(b"P")

        def getresponse(self):
            if mode == "timeout":
                signal.raise_signal(signal.SIGALRM)
            if mode == "lost":
                raise http.client.RemoteDisconnected("private diagnostic")
            status = b"307 Redirect" if mode == "redirect" else b"200 OK"
            if mode == "conflict":
                status += b"\r\nContent-Type: text/plain"
            if mode == "truncated":
                status += b"\r\nContent-Length: 10000"
            raw = b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n\r\n" + data

            class Stream:
                def makefile(self, *args):
                    return io.BytesIO(raw)

            reply = http.client.HTTPResponse(Stream())
            reply.begin()
            return reply

        def close(self):
            pass

    if mode == "connect":
        real_alarm = signal.alarm
        signal.alarm = lambda n: real_alarm(1 if n == 300 else n)
    if mode == "fsync":

        def fail(fd):
            raise OSError("private diagnostic")

        os.fsync = fail
    if mode == "stdout":
        os.dup2(os.open("/dev/full", os.O_WRONLY), sys.stdout.fileno())
    with patch.object(http.client, "HTTPSConnection", Service):
        sys.exit(gp.main(["--json", *args] if machine else args))


if __name__ == "__main__":
    isolated_client()
