import json
import subprocess
import sys
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "cli/gp.py"
FIXTURES = ROOT / "docs/fixtures"
EXAMPLE = json.loads((FIXTURES / "responses.json").read_text())
TOKEN = "fixture-bearer-only"
REPOS = "/api/v1/repos"
PULLS = REPOS + "/7/pulls"
PR = PULLS + "/42"
BASE = "3" * 40
HEAD = "7" * 40
TIPS = ["--base-oid", BASE, "--head-oid", HEAD]
BROWSE = ["7", "--ref", "fix/http", "--path", "notes.txt"]
CREATE = [
    "pr",
    "create",
    "7",
    "--base",
    "main",
    "--head",
    "fix/http",
    "--title",
    "Update notes",
    "--body",
    "",
]
COMMENT = ["pr", "comment", "7", "42", "--body", "That clarifies the change.", *TIPS]
PATCH = ["pr", "patch", "7", "42", "--path", "notes.txt", *TIPS]


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        url = urlsplit(self.path)
        self.server.calls.append(
            (
                self.command,
                url.path,
                parse_qs(url.query, keep_blank_values=True),
                self.headers,
                json.loads(body) if body else None,
            )
        )
        if self.server.status is None:
            return  # Lost acknowledgement after accepting the request.
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        if self.server.status in (302, 307):
            self.send_header("Location", "/unexpected")
        self.send_header("Content-Length", str(len(self.server.body) + self.server.missing))
        self.end_headers()
        self.wfile.write(self.server.body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"
        cls.addClassCleanup(cls.server.server_close)
        worker = threading.Thread(target=cls.server.serve_forever, args=(0.05,))
        worker.start()
        cls.addClassCleanup(worker.join, 3)
        cls.addClassCleanup(cls.server.shutdown)

    def invoke(self, args, reply=None, *, status=200, exit_code=0, machine=False, missing=0, **env):
        self.server.calls = []
        self.server.status = status
        self.server.body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.server.missing = missing
        command = [sys.executable, "-B", str(CLI)]
        if machine:
            command.append("--json")
        result = subprocess.run(
            command + args,
            text=True,
            capture_output=True,
            timeout=6,
            env={
                "GIT_PLATFORM_TOKEN": TOKEN,
                "GIT_PLATFORM_URL": self.origin,
                "http_proxy": "http://127.0.0.1:1",
                "no_proxy": "",
                "PYTHONUTF8": "1",
                **env,
            },
        )
        self.assertEqual(result.returncode, exit_code, result)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(TOKEN, result.stderr + result.stdout)
        if exit_code:
            self.assertEqual(result.stdout, "")
        self.assertEqual(len(self.server.calls), 0 if exit_code == 2 else 1)
        return result

    def test_all_commands_against_shared_examples(self):
        query = {"ref": ["fix/http"], "path": ["notes.txt"]}
        cases = [
            (["repo", "list"], "repos", REPOS, {}, None, "7  lab/relay"),
            (
                ["repo", "create", "relay"],
                "repo",
                REPOS,
                {},
                {"name": "relay"},
                "/git/lab/relay.git",
            ),
            (["branches", "7"], "branches", REPOS + "/7/branches", {}, None, "fix/http"),
            (["tree", *BROWSE], "tree", REPOS + "/7/tree", query, None, "blob  notes.txt"),
            (["blob", *BROWSE], "blob", REPOS + "/7/blob", query, None, "first\nafter\nlast\n"),
            (["pr", "list", "7"], "pulls", PULLS, {}, None, "#42  Update notes"),
            (
                CREATE,
                "pull",
                PULLS,
                {},
                dict(base="main", head="fix/http", title="Update notes", body=""),
                "fix/http -> main",
            ),
            (["pr", "show", "7", "42"], "detail", PR, {}, None, "That clarifies the change."),
            (["pr", "files", "7", "42"], "files", PR + "/files", {}, None, "notes.txt"),
            (
                PATCH,
                "patch",
                PR + "/patch",
                dict(path=["notes.txt"], base_oid=[BASE], head_oid=[HEAD]),
                None,
                (FIXTURES / "change.diff").read_text(),
            ),
            (
                COMMENT,
                "comment",
                PR + "/comments",
                {},
                dict(body="That clarifies the change.", base_oid=BASE, head_oid=HEAD),
                "Comment 1 by alex",
            ),
        ]
        for args, key, path, params, payload, text in cases:
            for machine in (True, False):
                with self.subTest(key=key, machine=machine):
                    response = EXAMPLE[key]
                    result = self.invoke(
                        args, response, machine=machine, status=201 if payload else 200
                    )
                    method, target, query, headers, body = self.server.calls[0]
                    self.assertEqual(
                        (method, target, query), ("POST" if payload else "GET", path, params)
                    )
                    self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                    self.assertEqual(headers["Host"], self.origin.removeprefix("http://"))
                    if payload:
                        self.assertEqual(headers["Content-Type"], "application/json")
                    if key in ("comment", "pull"):
                        request_id = body.pop("request_id")
                        self.assertEqual(uuid.UUID(request_id).version, 4)
                        self.assertIn(request_id, result.stderr)
                    else:
                        self.assertEqual(result.stderr, "")
                    self.assertEqual(body, payload)
                    if machine:
                        self.assertEqual(json.loads(result.stdout), response)
                    else:
                        self.assertIn(text, result.stdout)
                        if key in ("files", "detail", "comment"):
                            self.assertIn(BASE, result.stdout)
                            self.assertIn(HEAD, result.stdout)

    def test_replay_after_lost_acknowledgement(self):
        for args, key in ((CREATE, "pull"), (COMMENT, "comment")):
            with self.subTest(key=key):
                lost = self.invoke(args, status=None, exit_code=3, machine=True)
                notice, error = map(json.loads, lost.stderr.splitlines())
                original = self.server.calls[0][4]
                request_id = original["request_id"]
                self.assertEqual(notice, {"request_id": request_id})
                self.assertEqual(error["request_id"], request_id)
                self.assertIn("--request-id " + request_id, error["detail"])
                self.invoke([*args, "--request-id", request_id], EXAMPLE[key])
                self.assertEqual(self.server.calls[0][4], original)
                self.invoke(args, EXAMPLE[key])
                self.assertNotEqual(self.server.calls[0][4]["request_id"], request_id)

    def test_query_arguments_stay_separate_and_root_is_empty(self):
        ref = "work/é+#&"
        path = "nested/deep/# +%?&ref=other"
        self.invoke(["tree", "7", "--ref", ref], EXAMPLE["tree"])
        self.assertEqual(self.server.calls[0][2], {"ref": [ref], "path": [""]})
        self.invoke(["blob", "7", "--ref", ref, "--path", path], EXAMPLE["blob"])
        self.assertEqual(self.server.calls[0][2], {"ref": [ref], "path": [path]})

    def test_repo_create_lost_acknowledgement(self):
        lost = self.invoke(["repo", "create", "relay"], status=None, exit_code=3)
        self.assertIn("Check repo list", lost.stderr)
        self.assertNotIn("--request-id", lost.stderr)

    def test_discussion_preserves_historical_tips_without_loading_comparison(self):
        older = dict(EXAMPLE["comment"], head_oid="8" * 40, body="First review.")
        newer = dict(EXAMPLE["comment"], id=2)
        result = self.invoke(
            ["pr", "show", "7", "42"], dict(EXAMPLE["detail"], comments=[older, newer])
        )
        self.assertEqual(self.server.calls[0][1], PR)
        first, second = result.stdout.split("Comment 2")
        self.assertIn(older["head_oid"], first)
        self.assertIn(older["body"], first)
        self.assertIn(HEAD, second)
        self.assertIn(newer["body"], second)

    def test_refuse_invalid_configuration_without_request(self):
        for origin in [
            "https://127.0.0.1:8000",
            "http://localhost:8000",
            "http://127.0.0.2:8000",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1",
            self.origin + "/api",
            self.origin + "#fragment",
            self.origin + "?query",
            self.origin + "@localhost",
            self.origin + "\n",
            "http://user@127.0.0.1:8000",
        ]:
            with self.subTest(origin=origin):
                result = self.invoke(["repo", "list"], GIT_PLATFORM_URL=origin, exit_code=2)
                self.assertIn("GIT_PLATFORM_URL", result.stderr)
        for token in ("", "credential\r\nOther: header", "white space", "é"):
            result = self.invoke(["repo", "list"], GIT_PLATFORM_TOKEN=token, exit_code=2)
            self.assertIn("GIT_PLATFORM_TOKEN", result.stderr)

    def test_bad_arguments_do_not_send_requests(self):
        for args in (
            PATCH[:-2],
            COMMENT[:-2],
            COMMENT[:-4] + TIPS[2:],
            PATCH[:-1] + ["f00"],
            CREATE + ["--request-id", "new"],
            ["pr", "files", "0", "42"],
            ["branches", "7/branches"],
            ["pr", "show", "7", "-1"],
        ):
            with self.subTest(args=args):
                result = self.invoke(args, exit_code=2, machine=True)
                self.assertEqual(json.loads(result.stderr)["code"], "usage")

    def test_api_errors_and_redirects(self):
        for status, code in (
            (400, "invalid_input"),
            (401, "auth_required"),
            (403, "forbidden"),
            (404, "repository_not_found"),
            (404, "path_not_found"),
            (409, "comparison_unavailable"),
            (409, "request_id_conflict"),
            (413, "limit_exceeded"),
            (503, "service_unavailable"),
        ):
            with self.subTest(code=code):
                error = {"code": code, "detail": "Failed."}
                result = self.invoke(PATCH, error, status=status, exit_code=1, machine=True)
                self.assertEqual(json.loads(result.stderr), {**error, "status": status})
        result = self.invoke(COMMENT, EXAMPLE["error"], status=409, exit_code=1)
        self.assertIn("revision_changed", result.stderr)
        self.assertIn("Refresh the comparison.", result.stderr)
        self.assertNotIn("Outcome unknown", result.stderr)
        for status in (302, 307, 413, 502):
            result = self.invoke(CREATE, b"<html>private source</html>", status=status, exit_code=1)
            self.assertIn(f"HTTP {status}", result.stderr)
            self.assertNotIn("private source", result.stderr)
            if status != 413:
                self.assertIn("--request-id", result.stderr)

    def test_invalid_success_never_prints_partial_data(self):
        for args, data in (
            (["repo", "list"], {"items": [EXAMPLE["repo"], {}]}),
            (["repo", "list"], {"items": [{**EXAMPLE["repo"], "id": True}]}),
            (["branches", "7"], b"not JSON"),
            (["branches", "7"], b'{"items": [], "extra": NaN}'),
            (["tree", *BROWSE], {"oid": HEAD, "items": [None]}),
            (["blob", *BROWSE], {"oid": HEAD, "kind": "binary", "text": "oops"}),
            (["pr", "files", "7", "42"], {**EXAMPLE["files"], "files": ["x"] * 501}),
            (["pr", "show", "7", "42"], EXAMPLE["pull"]),
            (PATCH, {"kind": "text", "text": None}),
            (PATCH, {"kind": "text", "text": "x" * (512 * 1024 + 1)}),
            (COMMENT, {**EXAMPLE["comment"], "head_oid": BASE}),
            (CREATE, {**EXAMPLE["pull"], "title": "unrelated"}),
        ):
            with self.subTest(args=args):
                result = self.invoke(args, data, exit_code=3, machine=True)
                self.assertIn("invalid_response", result.stderr)
                if args in (COMMENT, CREATE):
                    self.assertIn("--request-id", result.stderr)
        self.invoke(PATCH, EXAMPLE["patch"], missing=5, exit_code=3)
        self.invoke(PATCH, EXAMPLE["patch"], status=206, exit_code=3)

    def test_empty_and_unavailable_previews(self):
        empty = self.invoke(["branches", "7"], {"items": []})
        self.assertIn("No branches", empty.stdout)
        files = self.invoke(["pr", "files", "7", "42"], {**EXAMPLE["files"], "files": []})
        self.assertIn("No changed files", files.stdout)
        self.assertIn(HEAD, files.stdout)
        for kind in ("binary", "unsupported", "too_large"):
            result = self.invoke(PATCH, {"kind": kind, "text": None})
            self.assertIn(kind, result.stdout)
        metadata = "diff --git a/tool b/tool\nold mode 100644\nnew mode 100755\n"
        result = self.invoke(PATCH, {"kind": "text", "text": metadata})
        self.assertEqual(result.stdout, metadata)

    def test_terminal_controls_and_error_secrets(self):
        unsafe = "ok\x1b]52;x;abc\x07\r\x9b\u202e\nnext"
        for machine in (False, True):
            response = {"kind": "text", "text": unsafe}
            result = self.invoke(PATCH, response, machine=machine)
            for char in "\x1b\x07\r\x9b\u202e":
                self.assertNotIn(char, result.stdout)
            if machine:
                self.assertEqual(json.loads(result.stdout), response)
            else:
                self.assertIn("\nnext", result.stdout)
        files = self.invoke(["pr", "files", "7", "42"], {**EXAMPLE["files"], "files": [unsafe]})
        self.assertNotIn("\nnext", files.stdout)
        self.assertNotIn("\x1b", files.stdout)
        result = self.invoke(
            PATCH, {"code": "invalid_input", "detail": unsafe + TOKEN}, status=400, exit_code=1
        )
        self.assertNotIn("\x1b", result.stderr)
        self.assertIn("[redacted]", result.stderr)
