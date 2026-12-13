import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from test_gp import CLI, FIXTURES, PR, REPOS, TIPS, TOKEN, LoopbackCase

CASES = json.loads((FIXTURES / "advice.json").read_bytes())
PREVIEW = CASES["preview"]
POLICY = ["advice", "policy", "7"]
SET = ["advice", "set-policy", "7", "--version", "0", "--routes"]
LIST = ["advice", "list", "7", "42"]
PINS = ["--model", "example-model", "--version", "1", "--generation", "2", *TIPS]


def command(action, route="openai-api"):
    return ["advice", action, "7", "42", "--route", route, *PINS]


def compact(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(origin, preview):
    return hashlib.sha256(compact(dict(origin=origin, preview=preview)).encode()).hexdigest()


class AdviceTests(LoopbackCase):
    def test_policy_and_list(self):
        for name in ("policy", "disabled", "unavailable"):
            policy = CASES[name]
            self.assertEqual(json.loads(self.invoke(POLICY, policy, machine=True).stdout), policy)
            self.assertEqual(self.server.calls[0][:3], ("GET", REPOS + "/7/advice-policy", {}))
        self.assertIn("openai-api", self.invoke(POLICY, CASES["unavailable"]).stdout)
        for csv in ("", "openai-api", "google-api,openai-codex"):
            args = [*SET, csv, "--request-id", CASES["set"]["request_id"]]
            self.invoke(args, CASES["ack"])
            call = self.server.calls[0]
            self.assertEqual(call[:3], ("POST", REPOS + "/7/advice-policy", {}))
            self.assertEqual(call[4], dict(CASES["set"], routes=csv))
        out = self.invoke([*LIST, "--before", "10"], dict(CASES["advice"], next=9))
        self.assertEqual(self.server.calls[0][:3], ("GET", PR + "/advice", {"before": ["10"]}))
        for field in ("alex", "example-model", "--before 9", "Check that", PREVIEW["head_oid"]):
            self.assertIn(field, out.stdout)
        self.assertEqual(
            json.loads(self.invoke(LIST, CASES["advice"], machine=True).stdout), CASES["advice"]
        )

    def test_old_host_and_denials(self):
        for code in ("not_found", "repository_not_found"):
            error = dict(code=code, detail="Unavailable.")
            human = self.invoke(POLICY, error, status=404, exit_code=1)
            self.assertEqual("may not support" in human.stderr, code == "not_found")
            machine = self.invoke(POLICY, error, status=404, exit_code=1, machine=True)
            self.assertEqual(json.loads(machine.stderr), dict(error, status=404))
        for error in CASES["errors"]:
            out = self.invoke(command("preview"), error, status=409, exit_code=1, machine=True)
            self.assertEqual(json.loads(out.stderr)["code"], error["code"])

    def test_policy_list_and_write_validation(self):
        row = CASES["advice"]["items"][0]
        for data in (
            dict(CASES["policy"], version=False),
            dict(CASES["policy"], available=["google-api"] * 2),
            dict(CASES["policy"], enabled=["other"]),
            dict(CASES["policy"], enabled=["openai-api", "google-api"]),
        ):
            self.invoke(POLICY, data, exit_code=3)
        for rows in (
            [dict(row, body=" ")],
            [dict(row, route="other")],
            [row, row],
            [dict(row, id=i) for i in range(26, 0, -1)],
        ):
            self.invoke(LIST, dict(items=rows, next=None), exit_code=3)
        self.invoke([*LIST, "--before", "9"], CASES["advice"], exit_code=3)
        self.invoke([*SET, ""], {"ok": 1}, exit_code=3)
        for csv in (
            "unknown",
            "openai-api,",
            "google-api, google-antigravity",
            "google-api,google-api",
        ):
            self.invoke([*SET, csv], exit_code=2)

    def test_preview_and_handoff(self):
        warnings = CASES["warnings"]
        for route in (*CASES["providers"], *CASES["handoff"]):
            preview = dict(PREVIEW, route=route)
            expected = digest(self.origin, preview)
            out = self.invoke(
                command("preview", route), preview, machine=True, PYTHONIOENCODING="ascii"
            )
            self.assertEqual(
                json.loads(out.stdout), dict(origin=self.origin, preview=preview, sha256=expected)
            )
            query = {
                key: [str(preview[key])]
                for key in ("route", "model", "generation", "version", "base_oid", "head_oid")
            }
            self.assertEqual(self.server.calls[0][:3], ("GET", PR + "/advice-preview", query))
            if route in CASES["providers"]:
                self.assertIn(warnings["api"], out.stderr)
                self.assertEqual(warnings["google-api"] in out.stderr, route == "google-api")
                continue
            self.assertIn(warnings["handoff"], out.stderr)
            self.assertNotIn(CASES["recipes"][route], out.stderr)
            args = [*command("run", route), "--handoff", "--confirm", expected]
            out = self.invoke(args, preview, machine=True)
            for message in (
                warnings["handoff"],
                CASES["recipes"][route],
                warnings["share"],
                CASES["handoff"][route],
                preview["model"],
            ):
                self.assertIn(message, out.stderr)
            prompt = preview["instruction"] + "\n" + compact(preview["files"])
            self.assertEqual(
                json.loads(out.stdout),
                dict(
                    route=route,
                    model=preview["model"],
                    kind="handoff",
                    sha256=expected,
                    text=prompt,
                ),
            )
            self.assertEqual(self.invoke(args, preview).stdout, prompt)
            changed = self.invoke(
                args, dict(preview, actor="other"), exit_code=2, calls=1, machine=True
            )
            self.assertEqual(json.loads(changed.stderr)["code"], "confirmation_changed")

    def test_preview_continuations_override_the_ambient_host(self):
        route = "openai-codex"
        out = self.invoke(command("preview", route), dict(PREVIEW, route=route))
        lines = [line for line in out.stdout.splitlines() if line.startswith("env ")]
        self.assertEqual(len(lines), 2)
        file = self.folder / "review"
        file.write_text("Check the wording.")
        decoy = self.folder / "cli/gp.py"
        decoy.parent.mkdir()
        decoy.write_text("raise SystemExit(42)")
        for line, action in zip(lines, ("run", "share"), strict=True):
            words = shlex.split(line)
            self.assertEqual(
                words[:8],
                [
                    "env",
                    "-u",
                    "GIT_PLATFORM_HTTPS_ORIGIN",
                    "GIT_PLATFORM_URL=" + self.origin,
                    sys.executable,
                    str(CLI),
                    "advice",
                    action,
                ],
            )
            if action == "share":
                self.server.body = json.dumps(CASES["shared"]).encode()
                self.assertEqual(words[-1], "FILE")
                words[-1] = str(file)
            result = subprocess.run(
                words,
                cwd=self.folder,
                capture_output=True,
                timeout=6,
                env={
                    "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                    "GIT_PLATFORM_TOKEN": TOKEN,
                    "GIT_PLATFORM_HTTPS_ORIGIN": "https://other.invalid",
                    "GIT_PLATFORM_URL": "http://127.0.0.1:1",
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row[0] for row in self.server.calls], ["GET", "GET", "POST"])

    def test_terminal_and_exact_unicode_prompt(self):
        route = "openai-codex"
        item = dict(path="雪\x1b[0m", patch="diff --git a/a b/a\n+雪\u202e\x1b[2J\n")
        preview = dict(PREVIEW, route=route, files=[item])
        expected = digest(self.origin, preview)
        out = self.invoke(command("preview", route), preview)
        for piece in (
            "\\u001b",
            "\\u202e",
            "icon.png",
            "binary",
            "--actor alex",
            "--origin " + self.origin,
            "--visibility-version 2",
            "--body-file",
            "--confirm " + expected,
        ):
            self.assertIn(piece, out.stdout)
        self.assertNotIn("\x1b", out.stdout)
        args = [*command("run", route), "--confirm", expected, "--handoff"]
        prompt = preview["instruction"] + "\n" + compact([item])
        self.assertEqual(self.invoke(args, preview).stdout, prompt)
        with patch("test_gp.CLI", str(Path(__file__).resolve())):
            tty = self.invoke(["terminal", *args], preview)
        self.assertNotIn("\x1b", tty.stdout)
        self.assertIn("Redirect", tty.stdout)
        self.assertEqual(json.loads(tty.stdout.splitlines()[-1]), prompt)

    def test_stale_or_empty_review_precedes_credentials(self):
        args = [*command("run"), "--output", self.folder / "answer", "--confirm"]
        for preview in (
            dict(PREVIEW, actor="other"),
            dict(PREVIEW, visibility_version=3),
            dict(PREVIEW, omitted=[]),
        ):
            out = self.invoke(
                [*args, digest(self.origin, PREVIEW)], preview, exit_code=2, machine=True, calls=1
            )
            self.assertEqual(json.loads(out.stderr)["code"], "confirmation_changed")
        empty = dict(PREVIEW, files=[])
        out = self.invoke(
            [*args, digest(self.origin, empty)], empty, exit_code=2, machine=True, calls=1
        )
        self.assertEqual(json.loads(out.stderr)["code"], "nothing_to_review")
        self.assertNotIn("advice run", self.invoke(command("preview"), empty).stdout)
        self.assertFalse((self.folder / "answer").exists())

    def test_invalid_commands_stay_local(self):
        confirm = ["--confirm", "a" * 64]
        for args in (
            [*command("run"), *confirm],
            [*command("run"), *confirm, "--handoff", "--output", "out"],
            [*command("run"), *confirm, "--output", "-"],
            [*command("run"), "--confirm", "A" * 64, "--output", "out"],
            [*command("run", "openai-codex"), *confirm],
            [*command("run", "openai-codex"), *confirm, "--handoff", "--output", "out"],
            [*command("run", "openai-codex"), *confirm, "--handoff", "--handoff"],
            [*command("preview"), "--model", "other"],
            [*command("preview"), "--url", "loopback"],
            [*command("share"), "--origin", self.origin],
            ["--anonymous", *POLICY],
            *[
                [value if arg == "example-model" else arg for arg in command("preview")]
                for value in ("a/b", "a" * 101, "-key", "a b", "雪")
            ],
        ):
            out = self.invoke(args, exit_code=2, machine=True)
            self.assertEqual(json.loads(out.stderr)["code"], "usage")

    def test_invalid_previews_fail_before_disclosure(self):
        file = PREVIEW["files"][0]
        omitted = PREVIEW["omitted"][0]
        for change in (
            dict(protocol=True),
            dict(protocol=2),
            dict(number=43),
            dict(repo_id=8),
            dict(actor="ALICE"),
            dict(visibility="shared"),
            dict(visibility_version=False),
            dict(version=1.0),
            dict(generation=True),
            dict(route="google-api"),
            dict(model="other"),
            dict(instruction="other"),
            dict(unknown=1),
            dict(base_oid=PREVIEW["head_oid"]),
            dict(head_oid=PREVIEW["base_oid"]),
            dict(files=[dict(file, path="../out")]),
            dict(files=[dict(file, patch="")]),
            dict(files=[dict(file, patch="diff --git a/a b/a\nnew file mode 120000\n")]),
            dict(files=[dict(file, patch="diff --git \0")]),
            dict(files=[dict(file, kind="binary")]),
            dict(files=[file, file]),
            dict(files=[dict(file, patch="diff --git " + "雪" * 22000)]),
            dict(files=[dict(file, path=str(i)) for i in range(21)]),
            dict(omitted=[dict(omitted, path=file["path"])]),
            dict(omitted=[dict(omitted, reason="new")]),
            dict(omitted=[dict(omitted, reason="file_limit")]),
            dict(omitted=[dict(omitted, path="\ud800")]),
            dict(omitted=[dict(omitted, path=str(i)) for i in range(500)]),
        ):
            out = self.invoke(
                command("preview"), dict(PREVIEW, **change), exit_code=3, machine=True
            )
            self.assertEqual(json.loads(out.stderr)["code"], "invalid_response")

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.share = [
            *command("share"),
            "--origin",
            self.origin,
            "--actor",
            "alex",
            "--visibility-version",
            "2",
            "--body-file",
        ]

    def test_replay_exact_bytes_after_loss(self):
        file = self.folder / "body"
        file.write_bytes("review 雪\r\n".encode())
        sha = hashlib.sha256(file.read_bytes()).hexdigest()
        out = self.invoke([*self.share, file], status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, out.stderr.splitlines())
        self.assertEqual(notice["sha256"], sha)
        key = notice["request_id"]
        self.assertEqual(uuid.UUID(key).version, 4)
        for flag in (
            "--request-id " + key,
            "--sha256 " + sha,
            "--actor alex",
            "--origin " + self.origin,
        ):
            self.assertIn(flag, error["detail"])
        call = self.server.calls[0]
        self.assertEqual(call[:3], ("POST", PR + "/advice", {}))
        self.assertEqual(
            call[4], dict(CASES["share"], body=file.read_bytes().decode(), request_id=key)
        )
        retry = [*self.share, file, "--request-id", key]
        self.invoke(retry, exit_code=2)
        retry.extend(["--sha256", sha])
        out = self.invoke(retry, CASES["shared"], machine=True)
        self.assertEqual(json.loads(out.stdout), CASES["shared"])
        self.assertEqual(self.server.calls[0][4], call[4])
        denied = self.invoke(retry, CASES["errors"][0], status=409, exit_code=1)
        self.assertIn("GIT_PLATFORM_TOKEN for alex", denied.stderr)
        file.write_bytes("review 雪\n".encode())
        changed = self.invoke(retry, exit_code=2, machine=True)
        self.assertEqual(json.loads(changed.stderr)["code"], "confirmation_changed")

    def test_stalled_or_interactive_stdin_never_shares(self):
        with patch("test_gp.CLI", str(Path(__file__).resolve())):
            for mode in ("interactive", "stalled", "closed"):
                self.invoke([mode, *self.share, "-"], stdin="private", exit_code=2)

    def test_share_boundaries_and_origin_before_file(self):
        wrong = ["https://other.invalid" if arg == self.origin else arg for arg in self.share]
        out = self.invoke([*wrong, self.folder / "missing"], exit_code=2, machine=True)
        self.assertEqual(json.loads(out.stderr)["code"], "confirmation_changed")
        body = "🧪" * 16000
        self.invoke([*self.share, "-"], CASES["shared"], stdin=body)
        self.assertEqual(self.server.calls[0][4]["body"], body)
        for bad in ("", " \t\n", "a\0b", "a" * 16001, body + "a"):
            self.invoke([*self.share, "-"], stdin=bad, exit_code=2)
        file = self.folder / "file"
        file.write_bytes(b"\xff")
        self.invoke([*self.share, file], exit_code=2)
        file.write_bytes(b"real")
        alias = self.folder / "alias"
        alias.symlink_to(file)
        directory = self.folder / "link"
        directory.symlink_to(self.folder)
        fifo = self.folder / "fifo"
        os.mkfifo(fifo)
        for path in (alias, directory / "file", fifo, self.folder):
            self.invoke([*self.share, path], exit_code=2)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import gp

    if sys.argv[1] == "closed":
        sys.stdin = None
    if sys.argv[1] == "stalled":

        def stall(size):
            assert size == 64001 and 0 < signal.alarm(0) <= 30
            signal.raise_signal(signal.SIGALRM)

        sys.stdin.buffer.read = stall
    stream = sys.stdin if sys.argv[1] == "interactive" else sys.stdout
    with patch.object(stream, "isatty", return_value=True):
        sys.exit(gp.main(sys.argv[2:]))
