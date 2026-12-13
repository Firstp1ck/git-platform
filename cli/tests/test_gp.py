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
        if self.headers.get("Content-Type") != "application/octet-stream":
            body = json.loads(body) if body else None
        url = urlsplit(self.path)
        self.server.calls.append(
            (
                self.command,
                url.path,
                parse_qs(url.query, keep_blank_values=True),
                self.headers,
                body,
            )
        )
        status, reply = self.server.status, self.server.body
        if self.server.preview is not None and len(self.server.calls) == 1:
            status, reply = 200, json.dumps(self.server.preview).encode()
        if 1 < len(self.server.calls) <= 1 + len(self.server.followups):
            status, response = self.server.followups[len(self.server.calls) - 2]
            if callable(response):
                return response(self, status)
            reply = json.dumps(response).encode()
        if status is None:
            return  # Lost acknowledgement after accepting the request.
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if status in (302, 307):
            self.send_header("Location", "/unexpected")
        self.send_header("Content-Length", str(len(reply) + self.server.missing))
        self.end_headers()
        self.wfile.write(reply)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class LoopbackCase(unittest.TestCase):
    @classmethod
    def configure(cls):
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"
        cls.environment = {"GIT_PLATFORM_URL": cls.origin}

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(cls.server.server_close)
        cls.configure()
        worker = threading.Thread(target=cls.server.serve_forever, args=(0.05,))
        worker.start()
        cls.addClassCleanup(worker.join, 3)
        cls.addClassCleanup(cls.server.shutdown)

    def invoke(
        self,
        args,
        reply=None,
        *,
        status=200,
        exit_code=0,
        machine=False,
        missing=0,
        preview=None,
        followups=(),
        calls=None,
        stdin=None,
        **env,
    ):
        self.server.calls = []
        self.server.preview = preview
        self.server.followups = followups
        self.server.status = status
        self.server.body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.server.missing = missing
        command = [sys.executable, "-B", str(CLI)]
        if machine:
            command.append("--json")
        environment = {
            "GIT_PLATFORM_TOKEN": TOKEN,
            "http_proxy": "http://127.0.0.1:1",
            "https_proxy": "http://127.0.0.1:1",
            "no_proxy": "",
            "PYTHONUTF8": "1",
            **self.environment,
            **env,
        }
        result = subprocess.run(
            command + args,
            input=stdin,
            text=True,
            capture_output=True,
            timeout=6,
            env={key: value for key, value in environment.items() if value is not None},
        )
        self.assertEqual(result.returncode, exit_code, result)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(TOKEN, result.stderr + result.stdout)
        if exit_code:
            self.assertEqual(result.stdout, "")
        if calls is None:
            calls = 0 if exit_code == 2 else 1
        self.assertEqual(len(self.server.calls), calls)
        return result


class ClientTests(LoopbackCase):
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


COLLAB = json.loads((FIXTURES / "collaboration.json").read_text())
ISSUES = REPOS + "/7/issues"
ISSUE = ISSUES + "/1"
THREADS = PR + "/threads"
NOTICES = "/api/v1/notifications"
SEARCH = ["search", "7", "--ref", "fix/http", "--query", "after"]
CREATE_ISSUE = ["issue", "create", "7", "--title", "Clarify retry notes"]
SHOW_ISSUE = ["issue", "show", "7", "1"]
ANCHOR = ["pr", "thread", "7", "42", *TIPS, "--path", "notes.txt", "--line", "2"]
NEW = [*ANCHOR, "--side", "new", "--body", "After which step?"]
OLD = [*ANCHOR, "--side", "old", "--body", "Should we keep this?"]
DISCUSSION = ["pr", "threads", "7", "42"]
REPLY = ["pr", "reply", "7", "42", "5", "--body", "After retry."]
INBOX = ["notifications", "list"]
DONE = ["notifications", "done", "12"]


class CollaborationTests(LoopbackCase):
    def test_reads_in_both_formats(self):
        cases = [
            (
                SEARCH,
                "search",
                REPOS + "/7/search",
                {"ref": ["fix/http"], "q": ["after"]},
                [HEAD, "notes.txt:2: after"],
            ),
            (
                SHOW_ISSUE,
                "issue",
                ISSUE,
                {},
                [
                    "Explain the fallback.",
                    "Pull requests: #42",
                    "Comment 1 by lab",
                    "See the proposed change.",
                ],
            ),
            (
                ["pr", "issues", "7", "42"],
                "pull_issues",
                PR + "/issues",
                {},
                ["#1", "Clarify retry notes"],
            ),
            (
                DISCUSSION,
                "threads",
                THREADS,
                {},
                ["Thread 5", "After which step?", "Reply 9", "After retry.", HEAD, BASE],
            ),
            (
                INBOX,
                "inbox_cursor_example",
                NOTICES,
                {"state": ["inbox"]},
                ["12", "lab/relay", "PR #42 thread 5", "Update notes", "alex", "--before 12"],
            ),
        ]
        for args, key, path, query, expected in cases:
            for machine in (True, False):
                with self.subTest(key=key, machine=machine):
                    result = self.invoke(args, COLLAB[key], machine=machine)
                    method, target, params, headers, body = self.server.calls[0]
                    self.assertEqual((method, target, params, body), ("GET", path, query, None))
                    self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                    self.assertEqual(result.stderr, "")
                    if machine:
                        self.assertEqual(json.loads(result.stdout), COLLAB[key])
                    else:
                        for value in expected:
                            self.assertIn(value, result.stdout)

    def test_writes_in_both_formats_and_explicit_retries(self):
        anchor = dict(path="notes.txt", line="2", base_oid=BASE, head_oid=HEAD)
        cases = [
            (
                CREATE_ISSUE,
                "created_issue",
                ISSUES,
                dict(title="Clarify retry notes", body=""),
                "#1",
            ),
            (
                [*CREATE_ISSUE, "--body", "  説明\n"],
                "created_issue",
                ISSUES,
                dict(title="Clarify retry notes", body="  説明\n"),
                "Clarify retry notes",
            ),
            (
                ["issue", "comment", "7", "1", "--body", "See the proposed change."],
                "issue_comment",
                ISSUE + "/comments",
                {"body": "See the proposed change."},
                "Comment 1 by lab",
            ),
            (
                ["issue", "close", "7", "1"],
                "ack",
                ISSUE + "/state",
                {"state": "closed"},
                "acknowledged",
            ),
            (
                ["issue", "reopen", "7", "1"],
                "ack",
                ISSUE + "/state",
                {"state": "open"},
                "acknowledged",
            ),
            (
                NEW,
                "created_thread",
                THREADS,
                dict(anchor, side="new", body="After which step?"),
                "notes.txt:2 (new)\n  | after",
            ),
            (
                OLD,
                "old_thread",
                THREADS,
                dict(anchor, side="old", body="Should we keep this?"),
                "notes.txt:2 (old)\n  | before",
            ),
            (REPLY, "reply", THREADS + "/5/replies", {"body": "After retry."}, "Reply 9 by lab"),
            (
                ["pr", "resolve", "7", "42", "5"],
                "ack",
                THREADS + "/5/state",
                {"state": "resolved"},
                "acknowledged",
            ),
            (
                ["pr", "reopen-thread", "7", "42", "5"],
                "ack",
                THREADS + "/5/state",
                {"state": "open"},
                "acknowledged",
            ),
            (DONE, "ack", NOTICES + "/12/state", {"state": "done"}, "acknowledged"),
            (
                ["notifications", "restore", "12"],
                "ack",
                NOTICES + "/12/state",
                {"state": "inbox"},
                "acknowledged",
            ),
        ]
        for name, action in (("link", "add"), ("unlink", "remove")):
            for kind, target in (("blocks", "3"), ("parent", "2"), ("pull", "1")):
                cases.append(
                    (
                        ["issue", name, "7", "1", kind, target],
                        "ack",
                        ISSUE + "/links",
                        dict(kind=kind, target=target, action=action),
                        "acknowledged",
                    )
                )
        ids = set()
        for args, key, path, payload, expected in cases:
            with self.subTest(args=args):
                result = self.invoke(
                    args, COLLAB[key], machine=True, status=200 if key == "ack" else 201
                )
                self.assertEqual(json.loads(result.stdout), COLLAB[key])
                method, target, query, headers, body = self.server.calls[0]
                self.assertEqual((method, target, query), ("POST", path, {}))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(headers["Content-Type"], "application/json")
                request_id = body["request_id"]
                self.assertEqual(uuid.UUID(request_id).version, 4)
                self.assertNotIn(request_id, ids)
                ids.add(request_id)
                self.assertEqual(json.loads(result.stderr), {"request_id": request_id})
                self.assertEqual(body, dict(payload, request_id=request_id))
                retry = self.invoke([*args, "--request-id", request_id], COLLAB[key])
                self.assertIn(expected, retry.stdout)
                self.assertIn(request_id, retry.stderr)
                self.assertEqual(self.server.calls[0][1], path)
                self.assertEqual(self.server.calls[0][4], body)

    def test_filter_after_validation_before_either_output(self):
        root = COLLAB["created_issue"]
        closed = dict(root, number=2, state="closed", title="Resolved")
        child = dict(root, number=3, parent=1, title="Child")
        rows = [child, closed, root]
        for flags, expected in (
            ([], rows),
            (["--state", "all"], rows),
            (["--state", "open"], [child, root]),
            (["--state", "closed"], [closed]),
            (["--top-level"], [closed, root]),
            (["--top-level", "--state", "open"], [root]),
        ):
            args = ["issue", "list", "7", *flags]
            result = self.invoke(args, {"items": rows}, machine=True)
            self.assertEqual(self.server.calls[0][1:3], (ISSUES, {}))
            self.assertEqual(json.loads(result.stdout), {"items": expected})
            result = self.invoke(args, {"items": rows})
            for row in rows:
                self.assertEqual(row["title"] in result.stdout, row in expected)
        self.invoke(args, {"items": [dict(child, title=None), root]}, exit_code=3)

    def test_show_reciprocal_links_and_historical_context(self):
        detail = dict(
            COLLAB["issue"], parent=2, children=[3, 4], blocks=[5], blocked_by=[6], pulls=[1]
        )
        result = self.invoke(SHOW_ISSUE, detail)
        for text in (
            "parent #2",
            "Children: #3, #4",
            "Blocks: #5",
            "Blocked by: #6",
            "Pull requests: #1",
        ):
            self.assertIn(text, result.stdout)
        old = dict(
            COLLAB["old_thread"], state="resolved", merge_base_oid="a" * 40, head_oid="b" * 40
        )
        new = dict(COLLAB["threads"]["items"][0], excerpt="")
        result = self.invoke(DISCUSSION, {"items": [old, new]})
        first, second = result.stdout.split("Thread 5")
        for text in ("resolved", "(old)", "before", BASE, "b" * 40, "a" * 40):
            self.assertIn(text, first)
        for text in ("(new)", HEAD, "Reply 9", "After retry."):
            self.assertIn(text, second)

    def test_search_encoding_empty_and_over_limit(self):
        query = "-é&ref=main +#?"
        ref = "new/é+#"
        args = ["search", "7", "--ref", ref, "--query=" + query]
        result = self.invoke(args, {"oid": HEAD, "items": []})
        self.assertEqual(self.server.calls[0][2], {"ref": [ref], "q": [query]})
        self.assertIn("No matches.", result.stdout)
        self.assertIn(HEAD, result.stdout)
        for error in ({"code": "limit_exceeded", "detail": "Too large."}, b"Request too large"):
            for machine in (False, True):
                result = self.invoke(args, error, status=413, exit_code=1, machine=machine)
                self.assertIn("narrow the query", result.stderr.lower())
                if machine:
                    self.assertEqual(json.loads(result.stderr)["status"], 413)

    def test_inbox_paging_and_notice_targets(self):
        notice = COLLAB["notifications"]["items"][0]
        rows = [
            dict(notice, id=11 - i, kind=kind, state="done", thread_id=5 if i < 2 else None)
            for i, kind in enumerate(
                ("reply", "thread", "issue", "issue_comment", "pull", "comment")
            )
        ]
        args = [*INBOX, "--state", "done", "--before", "12"]
        response = {"items": rows, "next": 6}
        result = self.invoke(args, response, machine=True)
        self.assertEqual(json.loads(result.stdout), response)
        self.assertEqual(self.server.calls[0][2], {"state": ["done"], "before": ["12"]})
        output = self.invoke(args, response).stdout
        self.assertIn("--state done --before 6", output)
        self.assertEqual(output.count("PR #42"), 4)
        self.assertEqual(output.count("Issue #42"), 2)
        self.assertEqual(output.count("thread 5"), 2)
        self.assertNotIn("--before", self.invoke(INBOX, COLLAB["notifications"]).stdout)
        self.assertIn("No notifications", self.invoke(INBOX, {"items": [], "next": None}).stdout)

    def test_failure_and_replay_after_lost_acknowledgement(self):
        for args, key in ((NEW, "created_thread"), (DONE, "ack")):
            lost = self.invoke(args, status=None, exit_code=3, machine=True)
            notice, error = map(json.loads, lost.stderr.splitlines())
            original = self.server.calls[0]
            request_id = notice["request_id"]
            self.assertEqual(error["request_id"], request_id)
            self.assertIn("--request-id " + request_id, error["detail"])
            retry = [*args, "--request-id", request_id]
            self.invoke(retry, COLLAB[key])
            self.assertEqual(self.server.calls[0][1], original[1])
            self.assertEqual(self.server.calls[0][4], original[4])
            denied = {"code": "not_found", "detail": "Gone."}
            result = self.invoke(retry, denied, status=404, machine=True, exit_code=1)
            self.assertNotIn("Outcome unknown", result.stderr)
            self.assertIn("not_found", result.stderr)

    def test_denial_conflict_and_stale_tip(self):
        long_path = "/".join(["é" * 110] * 5)
        long_thread = [*NEW[:9], long_path, *NEW[10:]]
        for args, status, code in (
            (["issue", "close", "7", "1"], 403, "forbidden"),
            (["pr", "resolve", "7", "42", "5"], 403, "forbidden"),
            (["issue", "link", "7", "1", "parent", "1"], 409, "relationship_conflict"),
            (["issue", "unlink", "7", "1", "pull", "2"], 404, "not_found"),
            (NEW, 409, "revision_changed"),
            (long_thread, 409, "revision_changed"),
            (long_thread, 413, "limit_exceeded"),
            (REPLY, 409, "request_id_conflict"),
            (DONE, 404, "not_found"),
            (SHOW_ISSUE, 404, "repository_not_found"),
            (DISCUSSION, 401, "auth_required"),
            (SEARCH, 404, "ref_not_found"),
        ):
            with self.subTest(args=args):
                response = {"code": code, "detail": "Access denied."}
                result = self.invoke(args, response, machine=True, status=status, exit_code=1)
                lines = result.stderr.splitlines()
                expected = dict(response, status=status)
                if self.server.calls[0][0] == "POST":
                    request_id = self.server.calls[0][4]["request_id"]
                    self.assertEqual(json.loads(lines[0]), {"request_id": request_id})
                    expected["request_id"] = request_id
                self.assertEqual(json.loads(lines[-1]), expected)

    def test_invalid_input_never_contacts_server(self):
        for args in (
            [*INBOX, "--before", "01"],
            [*INBOX, "--before", "1" * 19],
            [*INBOX, "--before", "1", "--before", "2"],
            [*INBOX, "--state", "all"],
            ["notifications", "done", "0"],
            ["issue", "list", "-1"],
            ["issue", "link", "7", "1", "child", "2"],
            ["issue", "link", "7", "1", "blocks", "0"],
            ["issue", "comment", "7", "1", "--body", " "],
            [*CREATE_ISSUE[:-1], " "],
            [*CREATE_ISSUE[:-1], "x" * 201],
            [*CREATE_ISSUE, "--body", "é" * 4001],
            [*SEARCH[:-1], "a\rb"],
            [*SEARCH[:-1], "a\nb"],
            [*SEARCH[:-1], " "],
            [*SEARCH[:-1], "🦋" * 201],
            [*SEARCH, "--ref", "other"],
            [*ANCHOR, "--body", "missing side"],
            [*ANCHOR, "--side", "left", "--body", "ok"],
            [*NEW[:6], *NEW[8:]],
            [*NEW[:9], "../bad", *NEW[10:]],
            [*NEW[:11], "0", *NEW[12:]],
            [*REPLY[:-1], "  "],
            [*REPLY, "--request-id", "bad"],
            [*DONE, "--request-id", str(uuid.uuid4()), "--request-id", str(uuid.uuid4())],
        ):
            with self.subTest(args=args[:4]):
                result = self.invoke(args, machine=True, exit_code=2)
                self.assertEqual(json.loads(result.stderr)["code"], "usage")

    def test_limits_count_code_points_bytes_and_thread_roots(self):
        title, body = "🦋" * 200, "é" * 4000
        self.invoke(
            ["issue", "create", "7", "--title", title, "--body", body],
            dict(COLLAB["created_issue"], title=title),
        )
        self.assertEqual(self.server.calls[0][4]["body"], body)
        path = "é" * 512
        thread = dict(COLLAB["created_thread"], path=path, excerpt="é" * 1000)
        args = NEW.copy()
        args[args.index("--path") + 1] = path
        self.invoke(args, thread)
        replies = [dict(COLLAB["reply"], id=i) for i in range(6, 105)]
        page = {"items": [dict(thread, replies=replies)]}
        self.assertEqual(json.loads(self.invoke(DISCUSSION, page, machine=True).stdout), page)
        page["items"].append(dict(thread, id=105))
        self.invoke(DISCUSSION, page, exit_code=3)

    def test_malformed_nested_data_and_acknowledgements_fail_closed(self):
        issue = COLLAB["issue"]
        thread = COLLAB["created_thread"]
        reply = COLLAB["reply"]
        notice = COLLAB["notifications"]["items"][0]
        hit = COLLAB["search"]["items"][0]
        for args, response in (
            (CREATE_ISSUE, dict(COLLAB["created_issue"], title="Other")),
            (SHOW_ISSUE, dict(issue, number=2)),
            (SHOW_ISSUE, dict(issue, parent=True)),
            (SHOW_ISSUE, dict(issue, children=[3, 2])),
            (SHOW_ISSUE, dict(issue, blocks=[1])),
            (SHOW_ISSUE, dict(issue, blocked_by=["3"])),
            (SHOW_ISSUE, dict(issue, comments=[dict(reply, author="Bad")])),
            (SHOW_ISSUE, dict(issue, comments=[dict(reply, id=i) for i in range(1, 102)])),
            (SHOW_ISSUE, dict(issue, body="x" * 4001)),
            (["pr", "issues", "7", "42"], {"items": [None]}),
            (NEW, dict(thread, side="old")),
            (NEW, dict(thread, head_oid=BASE)),
            (NEW, dict(thread, line=True)),
            (NEW, dict(thread, excerpt=None)),
            (NEW, dict(thread, merge_base_oid="short")),
            (NEW, dict(thread, path="other")),
            (NEW, dict(thread, replies=[reply])),
            (NEW, dict(thread, body="wrong")),
            (REPLY, dict(reply, body="wrong")),
            (REPLY, dict(reply, created_at="yesterday")),
            (DISCUSSION, {"items": [thread, dict(thread, state="closed")]}),
            (DISCUSSION, {"items": [dict(thread, replies=[dict(reply, id=False)])]}),
            (DISCUSSION, {"items": [thread, thread]}),
            (DISCUSSION, {"items": [dict(thread, excerpt="x" * 1001)]}),
            (SEARCH, {"oid": HEAD, "items": [dict(hit, line=0)]}),
            (SEARCH, {"oid": HEAD, "items": [dict(hit, text="AFTER")]}),
            (SEARCH, {"oid": HEAD, "items": [dict(hit, path="\ud800")]}),
            (SEARCH, {"oid": HEAD, "items": [dict(hit, text="after" + "x" * 524288)]}),
            (SEARCH, {"oid": HEAD, "items": [dict(hit, line=i + 1) for i in range(201)]}),
            (SEARCH, {"oid": "bad", "items": []}),
            (INBOX, {"items": [notice], "next": True}),
            (INBOX, {"items": [notice], "next": 11}),
            (INBOX, {"items": [notice, notice], "next": None}),
            (INBOX, {"items": [dict(notice, kind="issue")], "next": None}),
            (INBOX, {"items": [dict(notice, thread_id=None)], "next": None}),
            (INBOX, {"items": [dict(notice, state="done")], "next": None}),
            (INBOX, {"items": [dict(notice, id=60 - i) for i in range(51)], "next": None}),
            ([*INBOX, "--before", "12"], COLLAB["notifications"]),
            (DONE, {"ok": 1}),
            (DONE, {"ok": False}),
            (DONE, b'{"ok":false,"ok":true}'),
            (DONE, {"ok": True, "private": "body"}),
        ):
            with self.subTest(args=args):
                result = self.invoke(args, response, machine=True, exit_code=3)
                error = json.loads(result.stderr.splitlines()[-1])
                self.assertEqual(error["code"], "invalid_response")
                if self.server.calls[0][0] == "POST":
                    self.assertIn("--request-id", error["detail"])

    def test_untrusted_content_is_safe_in_terminal_and_exact_in_json(self):
        value = "after\x1b]52;bad\x07\r\u202e"
        path = value + "\nfake"
        for args, data in (
            (SHOW_ISSUE, dict(COLLAB["issue"], title=path, body=value)),
            (SEARCH, {"oid": HEAD, "items": [dict(path=path, line=1, text=value)]}),
            (
                DISCUSSION,
                {"items": [dict(COLLAB["old_thread"], path=path, excerpt=value, body=value)]},
            ),
            (
                INBOX,
                {"items": [dict(COLLAB["notifications"]["items"][0], title=path)], "next": None},
            ),
        ):
            human = self.invoke(args, data).stdout
            for char in ("\x1b", "\x07", "\r", "\u202e", "\nfake"):
                self.assertNotIn(char, human)
            self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
