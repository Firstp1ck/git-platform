"""Exercise selectors, scripting and browser return links against an isolated host."""

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_advice import CASES, PREVIEW, command
from test_gp import CLI, EXAMPLE, FIXTURES, TOKEN, LoopbackCase

TOOLING = json.loads((FIXTURES / "tooling.json").read_bytes())
SCHEMA = TOOLING["schema_example"]
IDENTITY = TOOLING["identity"]
WORK = ["--account", "WORK"]
OTHER = "other-synthetic-credential"
REQUEST_ID = "e70b1359-16ae-4d61-b352-3ae58b4ca5b6"
SUBMIT = ["api", "/repos/7/issues", "--method", "POST", "--request-id", REQUEST_ID, "--input", "-"]


class AccountTests(LoopbackCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.home / ".config/git-platform/accounts.json"
        self.environment = dict(
            HOME=str(self.home),
            TMPDIR=str(self.home),
            GIT_PLATFORM_URL=self.origin,
            GIT_PLATFORM_TOKEN_WORK=OTHER,
            PATH=os.defpath,
        )

    def add(self, user="lab"):
        self.invoke(
            ["account", "add", "WORK", "--user", user, "--origin", self.origin + "/"],
            dict(IDENTITY, user=user),
            GIT_PLATFORM_URL="http://127.0.0.1:1",
        )
        self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + OTHER)

    def test_private_configuration_status_and_no_fallback(self):
        self.invoke(["repo", "list"], EXAMPLE["repos"], PATH="")
        self.assertFalse(self.file.parent.exists())
        self.add()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            json.loads(self.file.read_text()),
            dict(version=1, accounts=dict(WORK=dict(user="lab", origin=self.origin)), bindings={}),
        )
        out = self.invoke(
            ["account", "list"],
            calls=0,
            machine=True,
            GIT_PLATFORM_TOKEN=None,
            GIT_PLATFORM_TOKEN_WORK=None,
        )
        self.assertEqual(
            json.loads(out.stdout)["items"],
            [dict(name="WORK", user="lab", origin=self.origin, bindings=[])],
        )
        self.invoke(
            ["account", "add", "WORK", "--user", "lab", "--origin", self.origin], exit_code=2
        )
        self.invoke([*WORK, "account", "list"], exit_code=2)
        self.invoke(["--anonymous", "account", "list"], exit_code=2)
        for env in (
            dict(GIT_PLATFORM_TOKEN_WORK=None),
            dict(GIT_PLATFORM_TOKEN_WORK="pkg_" + "x" * 43),
            dict(GIT_PLATFORM_URL=self.origin + "1"),
        ):
            self.invoke([*WORK, "repo", "list"], exit_code=2, **env)
        result = self.invoke(
            [*WORK, "auth", "status"], IDENTITY, machine=True, GIT_PLATFORM_URL=None
        )
        self.assertEqual(
            json.loads(result.stdout),
            dict(name="WORK", origin=self.origin, source="flag", identity=IDENTITY),
        )
        result = self.invoke(
            [*WORK, "repo", "list"], TOOLING["read_identity"], machine=True, exit_code=2, calls=1
        )
        self.assertEqual(json.loads(result.stderr), TOOLING["wrong_user"])
        self.assertNotIn("alex", result.stderr)
        self.invoke([*WORK, "repo", "list"], IDENTITY, followups=[(200, EXAMPLE["repos"])], calls=2)
        self.assertEqual(
            [call[1] for call in self.server.calls], ["/api/v1/account/identity", "/api/v1/repos"]
        )
        self.assertTrue(
            all(call[3]["Authorization"] == "Bearer " + OTHER for call in self.server.calls)
        )
        self.invoke(
            [*WORK, "--anonymous", "explore"],
            dict(items=[], next=None),
            GIT_PLATFORM_TOKEN_WORK=None,
        )
        self.assertNotIn("Authorization", self.server.calls[0][3])
        self.invoke(
            ["account", "remove", "WORK"],
            calls=0,
            GIT_PLATFORM_TOKEN=None,
            GIT_PLATFORM_TOKEN_WORK=None,
        )
        self.invoke([*WORK, "repo", "list"], exit_code=2)

    def test_corrupt_files_permissions_symlinks_and_concurrent_update(self):
        self.add()
        raw = self.file.read_bytes()
        for bad in (
            b"{}",
            raw.replace(b'"version":1', b'"version":1,"version":1'),
            raw.replace(b'"bindings":{}', b'"bindings":{"/tmp":"GONE"}'),
            b"x" * 262145,
        ):
            self.file.write_bytes(bad)
            self.invoke(["account", "remove", "WORK"], exit_code=2)
            self.assertEqual(self.file.read_bytes(), bad)
        self.file.write_bytes(raw)
        for path, mode in (
            (self.home, 0o775),
            (self.home / ".config", 0o777),
            (self.file.parent, 0o755),
            (self.file, 0o644),
        ):
            path.chmod(mode)
            self.invoke(["account", "list"], exit_code=2)
            self.assertEqual(path.stat().st_mode & 0o777, mode)
            path.chmod(0o600 if path == self.file else 0o700)
        for path in (self.file, self.file.parent, self.home / ".config"):
            moved = path.with_name("moved")
            path.rename(moved)
            path.symlink_to(moved)
            self.invoke(["account", "list"], exit_code=2)
            self.invoke(["--help"], calls=0)
            self.invoke(["--version"], calls=0)
            path.unlink()
            moved.rename(path)
        alias = self.home / "home"
        alias.symlink_to(self.home)
        self.invoke(["account", "list"], HOME=str(alias), exit_code=2)
        with (
            patch.object(sys, "path", [str(CLI.parent), *sys.path]),
            patch.dict(os.environ, self.environment, clear=True),
        ):
            import gp_accounts

            data, snapshot = gp_accounts.load()
            self.file.write_bytes(raw + b" ")
            with self.assertRaises(gp_accounts.UsageError):
                gp_accounts.save(data, snapshot)
            self.assertEqual(self.file.read_bytes(), raw + b" ")

    def test_old_host_and_named_schema_authentication(self):
        self.add()
        missing = dict(code="not_found", detail="Missing.")
        result = self.invoke([*WORK, "repo", "list"], missing, status=404, exit_code=1)
        self.assertIn("newer host", result.stderr)
        self.invoke(["repo", "list"], EXAMPLE["repos"])
        for args in (["schema"], ["--anonymous", "schema"], ["--anonymous", "api", "/schema"]):
            result = self.invoke([*WORK, *args], SCHEMA, GIT_PLATFORM_TOKEN_WORK=None)
            self.assertEqual(json.loads(result.stdout), SCHEMA)
            self.assertNotIn("Authorization", self.server.calls[0][3])
        for path in ("/schema", "/account/identity"):
            result = self.invoke([*WORK, "api", path], IDENTITY, followups=[(200, SCHEMA)], calls=2)
            self.assertEqual(json.loads(result.stdout), SCHEMA if path == "/schema" else IDENTITY)
            self.assertEqual(
                [call[1] for call in self.server.calls],
                ["/api/v1/account/identity", "/api/v1/schema"],
            )
            self.assertTrue(
                all(call[3]["Authorization"] == "Bearer " + OTHER for call in self.server.calls)
            )
        self.assertIn("upgrade", self.invoke(["schema"], missing, status=404, exit_code=1).stderr)

    def test_bound_preview_continuations_across_directories_and_origins(self):
        self.add("alex")
        root = self.home / "bound"
        env = dict(self.environment, GIT_PLATFORM_TOKEN=TOKEN)
        subprocess.run(["git", "init", "-q", root], env=env, check=True, timeout=5)

        def gp(args, cwd, **overrides):
            return subprocess.run(
                args, cwd=cwd, env={**env, **overrides}, capture_output=True, text=True, timeout=6
            )

        client = [sys.executable, "-B", CLI]
        bind = gp([*client, "account", "bind", "WORK"], root)
        self.assertEqual(bind.returncode, 0, bind.stderr)
        self.invoke(["account", "remove", "WORK"], exit_code=2)
        route = "openai-codex"
        preview = dict(PREVIEW, route=route)
        identity = dict(IDENTITY, user="alex")
        self.server.body = json.dumps(identity).encode()
        self.server.followups = [
            (200, preview),
            (200, identity),
            (200, preview),
            (200, identity),
            (200, CASES["shared"]),
        ]
        out = gp([*client, *command("preview", route)], root)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = [shlex.split(line) for line in out.stdout.splitlines() if line.startswith("env ")]
        self.assertEqual(len(lines), 2)
        file = self.home / "review"
        file.write_text("Reviewed text")
        for words, action in zip(lines, ("run", "share"), strict=True):
            self.assertEqual(
                words[:10],
                [
                    "env",
                    "-u",
                    "GIT_PLATFORM_HTTPS_ORIGIN",
                    "GIT_PLATFORM_URL=" + self.origin,
                    sys.executable,
                    str(CLI),
                    *WORK,
                    "advice",
                    action,
                ],
            )
            if action == "share":
                words[-1] = str(file)
            result = gp(
                words,
                self.home,
                GIT_PLATFORM_URL="http://127.0.0.1:1",
                GIT_PLATFORM_HTTPS_ORIGIN="https://other.invalid",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[0] for call in self.server.calls], ["GET"] * 5 + ["POST"])
        self.assertTrue(
            all(call[3]["Authorization"] == "Bearer " + OTHER for call in self.server.calls)
        )
        words = lines[-1]
        failure = self.invoke(
            words[6:],
            identity,
            followups=[(409, dict(code="actor_changed", detail="Retry."))],
            calls=2,
            exit_code=1,
        )
        self.assertIn("GIT_PLATFORM_TOKEN_WORK", failure.stderr)
        self.assertIn("--account WORK", failure.stderr)
        self.assertNotIn(OTHER, failure.stderr)
        retry = self.invoke(words[6:], identity, followups=[(None, None)], calls=2, exit_code=3)
        self.assertIn("GIT_PLATFORM_TOKEN_WORK", retry.stderr)
        self.assertIn("--account WORK", retry.stderr)
        changed = dict(json.loads(self.file.read_text()))
        changed["accounts"]["WORK"]["origin"] = "http://127.0.0.1:1"
        self.file.write_text(json.dumps(changed))
        self.server.calls = []
        for words in lines:
            self.assertEqual(gp(words, self.home).returncode, 2)
        self.assertFalse(self.server.calls)
        self.invoke(
            ["account", "unbind", "--path", str(root)], calls=0, GIT_PLATFORM_TOKEN_WORK=None
        )
        self.invoke(["account", "remove", "WORK"], calls=0)


class ScriptTests(LoopbackCase):
    def test_templates_future_descriptors_and_local_exclusions(self):
        known = SCHEMA["operations"][0]
        unknown = dict(known, path="/future", access="future", extra=True)
        extended = dict(SCHEMA, extra=1, operations=[*SCHEMA["operations"], unknown])
        self.assertEqual(json.loads(self.invoke(["schema"], extended).stdout), extended)
        self.invoke(["api", "/account/identity"], extended, followups=[(200, IDENTITY)], calls=2)
        self.invoke(["api", "/future"], extended, calls=1, exit_code=2)
        for bad in (
            dict(SCHEMA, version=True),
            dict(SCHEMA, version=2),
            dict(SCHEMA, operations=[known, known]),
            dict(
                SCHEMA,
                operations=[dict(known, path="/people/{user}"), dict(known, path="/people/{id}")],
            ),
            dict(SCHEMA, operations=[dict(known, query=None)]),
        ):
            self.invoke(["schema"], bad, exit_code=3)
        for path in TOOLING["generic_read_exclusions"]:
            concrete = re.sub(r"\{[^}]+\}", "7", path)
            catalog = dict(SCHEMA, operations=[dict(known, path=concrete)])
            self.invoke(["api", concrete], catalog, calls=1, exit_code=2)
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_api import EXCLUDED, WRITES
        self.assertEqual(list(WRITES), TOOLING["generic_writes"])
        self.assertEqual(list(EXCLUDED), TOOLING["generic_read_exclusions"])

    def test_projection_and_cursor_integrity(self):
        args = ["api", "/repos", "--fields", "name", "--query", "before=30", "--paginate"]
        row = dict(name="title\n\x1b[0m")
        first = dict(items=[row], next=10)
        last = dict(items=[row], next=None)
        result = self.invoke(args, SCHEMA, followups=[(200, first), (200, last)], calls=3)
        self.assertEqual(json.loads(result.stdout), dict(items=[row, row], next=None))
        self.assertNotIn("\x1b", result.stdout)
        for i, start in enumerate(("30", "10"), 1):
            self.assertEqual(
                self.server.calls[i][2], dict(before=[start], limit=["25"], fields=["name"])
            )
        for bad in (
            dict(items=[], next=1),
            dict(first, next=10),
            dict(first, next=True),
            dict(first, extra=1),
            dict(items=[dict(row, id=1)], next=None),
        ):
            result = self.invoke(
                args, SCHEMA, followups=[(200, first), (200, bad)], calls=3, exit_code=3
            )
            self.assertIn("before=30", result.stderr)
        self.invoke(["api", "/search/code", "--paginate"], SCHEMA, exit_code=2, calls=1)
        args = ["api", "/repos", "--fields", "name", "--paginate"]
        pages = [(200, dict(items=[row], next=i)) for i in range(100, 0, -1)]
        result = self.invoke(args, SCHEMA, followups=pages, calls=101, exit_code=3)
        self.assertIn("100 pages", result.stderr)
        self.assertIn("--query before=ID", result.stderr)

    def test_ranked_cursor_checked_without_reordering(self):
        args = ["api", "/search/code", "--query", "q=word", "--query", "before=30"]
        page = dict(items=[{"repo": {"id": 8}}, {"repo": {"id": 10}}], next=8)
        result = self.invoke(args, SCHEMA, followups=[(200, page)], calls=2)
        self.assertEqual(json.loads(result.stdout), page)
        for bad in (
            dict(page, next=False),
            dict(page, next={}),
            dict(page, next=30),
            dict(page, next=5),
            dict(page, next=9),
            dict(page, items=[]),
        ):
            self.invoke(args, SCHEMA, followups=[(200, bad)], calls=2, exit_code=3)

    def test_script_diagnostics_preserve_interrupted_start(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            import gp

        start = ["api", "/repos", "--fields", "name", "--query", "before=30", "--paginate"]
        first = dict(items=[dict(name="private")], next=10)
        for args, replies, status in (
            (start, [SCHEMA, first, KeyboardInterrupt()], 130),
            (["schema"], [OSError()], 3),
        ):
            out, err = io.StringIO(), io.StringIO()
            with (
                patch.dict(
                    os.environ, {"GIT_PLATFORM_TOKEN": TOKEN, **self.environment}, clear=True
                ),
                patch("gp_http.Client.api", side_effect=replies),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                self.assertEqual(gp.main(args), status)
            self.assertEqual(out.getvalue(), "")
            result = json.loads(err.getvalue())
            if status == 130:
                self.assertIn("before=30", result["detail"])
                self.assertEqual(result["code"], "interrupted")
            else:
                self.assertEqual(result["code"], "io_error")

    def test_output_failure_preserves_original_start(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            import gp

        args = ["api", "/repos", "--fields", "name", "--query", "before=30", "--paginate"]
        final = dict(items=[dict(name="private")], next=None)
        for error, status in ((KeyboardInterrupt(), 130), (OSError(), 3)):
            err = io.StringIO()
            with (
                patch.dict(
                    os.environ, {"GIT_PLATFORM_TOKEN": TOKEN, **self.environment}, clear=True
                ),
                patch("gp_http.Client.api", side_effect=[SCHEMA, final]),
                patch("sys.stdout") as output,
                contextlib.redirect_stderr(err),
            ):
                output.flush.side_effect = error
                self.assertEqual(gp.main(args), status)
            self.assertIn("before=30", json.loads(err.getvalue())["detail"])

    def test_single_page_errors_oversize_and_retry_after(self):
        args = ["api", "/repos/7/pulls", "--query", "limit=26"]
        self.invoke(
            args,
            SCHEMA,
            followups=[(400, dict(code="invalid_input", detail="Limit."))],
            calls=2,
            exit_code=1,
        )
        self.assertEqual(self.server.calls[-1][2], {"limit": ["26"]})
        for delay in ("35", "0", "+35", "86401", "tomorrow"):

            def throttled(handler, status, delay=delay):
                handler.send_response(status)
                handler.send_header("Retry-After", delay)
                handler.end_headers()
                handler.wfile.write(b'{"code":"rate_limited","detail":"Try again later."}')

            result = self.invoke(args, SCHEMA, followups=[(429, throttled)], calls=2, exit_code=1)
            expected = dict(TOOLING["throttled"])
            if delay != "35":
                del expected["retry_after"]
            self.assertEqual(json.loads(result.stderr), expected)

        def oversized(handler, status):
            handler.send_response(status)
            handler.send_header("Content-Length", str(8 * 1024 * 1024 + 1))
            handler.end_headers()

        result = self.invoke(args, SCHEMA, followups=[(200, oversized)], calls=2, exit_code=3)
        self.assertIn("--fields", result.stderr)

    def test_paths_bodies_and_unknown_write(self):
        for path in (
            "//host",
            "/a?x",
            "/a#x",
            "/%2f",
            "/x/../y",
            "/a\\b",
            "/a\r",
            "https://host/",
            "/repos/{id}",
        ):
            self.invoke(["api", path], exit_code=2)
        for path in (
            "/login",
            "/account/tokens",
            "/repos/7/pulls/42/advice",
            "/repos/7/automation/workflows/5/dispatch",
        ):
            self.invoke(["api", path, *SUBMIT[2:]], stdin="{}", exit_code=2)
        for body in ('{"title":"x","title":"x"}', '{"request_id":"x"}', "[]", '{"body":NaN}'):
            self.invoke(SUBMIT, stdin=body, exit_code=2)
        result = self.invoke(
            SUBMIT,
            SCHEMA,
            stdin='{"title":"private text"}',
            followups=[(None, None)],
            exit_code=3,
            calls=2,
        )
        self.assertEqual(self.server.calls[1][4], dict(title="private text", request_id=REQUEST_ID))
        self.assertNotIn("private text", result.stderr)
        self.assertIn("POST /repos/7/issues", result.stderr)
        self.assertIn(REQUEST_ID, result.stderr)

    def test_single_write_from_regular_file_and_credential_exclusions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "request.json"
            path.write_text('{"body":"Review α","title":"Issue"}')
            result = self.invoke(
                [*SUBMIT[:-1], path], SCHEMA, followups=[(201, {"number": 1})], calls=2
            )
            self.assertEqual(json.loads(result.stdout), {"number": 1})
            self.assertEqual(
                self.server.calls[1][4], dict(title="Issue", body="Review α", request_id=REQUEST_ID)
            )
            link = Path(folder) / "link"
            link.symlink_to(path)
            self.invoke([*SUBMIT[:-1], link], exit_code=2)
            path.write_text('{"title":"' + "x" * (1024 * 1024 - 20) + '"}')
            self.invoke([*SUBMIT[:-1], path], exit_code=2)
        self.invoke(SUBMIT, stdin='{"password":"private"}', exit_code=2)
        self.invoke(["api", "/repos", "--query", "token=private"], exit_code=2)

    def test_numeric_links_threads_and_lf_lines(self):
        repo = dict(EXAMPLE["repo"], clone_url=self.origin + "/git/lab/relay.git")
        path = "notes α #.txt"
        args = ["browse", "lab/old", "--ref", "fix/http", "--path", path, "--line"]
        blob = dict(EXAMPLE["blob"], text="a\rb\u2028c\nd\n")
        out = self.invoke(
            [*args, "2"], IDENTITY, followups=[(200, repo), (200, blob)], machine=True, calls=3
        )
        url = urlsplit(json.loads(out.stdout)["url"])
        self.assertEqual(url.path, "/repos/7")
        self.assertEqual(
            parse_qs(url.query),
            dict(ref=["fix/http"], path=[path], view=["blob"], line=["2"], oid=[blob["oid"]]),
        )
        self.invoke(
            [*args, "3"], IDENTITY, followups=[(200, repo), (200, blob)], exit_code=2, calls=3
        )
        threads = json.loads((FIXTURES / "collaboration.json").read_bytes())["threads"]
        review = ["browse", "7", "--pr", "42", "--thread", "5"]
        result = self.invoke(
            review,
            IDENTITY,
            followups=[(200, repo), (200, EXAMPLE["detail"]), (200, threads)],
            calls=4,
        )
        self.assertEqual(
            result.stdout.strip(), self.origin + "/repos/7/pulls/42?tab=discussion&thread=5"
        )
        self.invoke([*review, "--tab", "files"], exit_code=2)
