import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from .base import git


class SmartHTTPTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.http = build_opener(ProxyHandler({}))
        self.env = {**os.environ, "GIT_PLATFORM_DATA": str(self.root)}
        self.manage("migrate", "--noinput")
        self.users = {}
        helper = self.root / "askpass"
        helper.write_text(
            '#!/bin/sh\ncase "$1" in\n Username*) echo "$ACCOUNT";;\n *) echo "$TOKEN";;\nesac\n'
        )
        helper.chmod(0o700)
        for username in ["lab", "alex"]:
            self.manage("create_user", username, "--password-stdin", stdin="test-password\n")
            self.users[username] = {
                "ACCOUNT": username,
                "TOKEN": self.manage("issue_token", username),
                "GIT_ASKPASS": str(helper),
            }
        self.start()

    def start(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.server = subprocess.Popen(
            [sys.executable, "manage.py", "serve", "--port", str(port)],
            env=self.env,
            start_new_session=True,
        )
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and self.server.poll() is None:
            try:
                with self.http.open(self.origin + "/api/v1/session", timeout=1) as response:
                    if response.status == 200:
                        return
            except URLError:
                time.sleep(0.05)
        self.fail("Loopback server did not start")

    def stop(self):
        if self.server.poll() is None:
            os.killpg(self.server.pid, signal.SIGTERM)
            try:
                self.server.wait(timeout=75)
            except subprocess.TimeoutExpired:
                os.killpg(self.server.pid, signal.SIGKILL)
                self.server.wait(timeout=5)
                raise
            if self.server.returncode:
                raise RuntimeError("The test server did not shut down cleanly")

    def manage(self, *args, stdin=None):
        result = subprocess.run(
            [sys.executable, "manage.py", *args],
            env=self.env,
            input=stdin,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=15,
        )
        return result.stdout.strip()

    def api(self, path, user, data=None):
        request = Request(
            self.origin + "/api/v1" + path,
            headers={
                "Authorization": "Bearer " + self.users[user]["TOKEN"],
                "Content-Type": "application/json",
            },
            data=json.dumps(data).encode() if data else None,
        )
        with self.http.open(request, timeout=5) as response:
            self.assertIn("no-store", response.headers["Cache-Control"])
            return json.load(response)

    def test_chunked_wire_overhead_does_not_reduce_decoded_limit(self):
        chunk = bytes(65536)
        for extra, status in ((b"", 401), (b"x", 413)):
            connection = HTTPConnection(self.origin.removeprefix("http://"), timeout=10)
            try:
                # At the limit the body reaches authentication. One byte
                # above it must fail before the Git adapter runs.
                connection.request(
                    "POST",
                    "/git/lab/relay.git/git-receive-pack",
                    body=[chunk] * 1024 + [extra],
                    encode_chunked=True,
                )
                with connection.getresponse() as response:
                    self.assertEqual(response.status, status)
            finally:
                connection.close()

    def test_push_clone_fetch_and_revoke(self):
        repo = self.api("/repos", "lab", {"name": "relay"})
        url = repo["clone_url"]
        self.assertEqual(url, self.origin + "/git/lab/relay.git")
        owner, member = self.users["lab"], self.users["alex"]
        source = self.root / "source"
        git(self.root, "init", "-b", "main", str(source))
        (source / "payload").write_bytes(os.urandom(2 * 1024**2))
        git(source, "add", "payload")
        git(source, "commit", "-m", "initial payload")
        git(source, "-c", "http.postBuffer=65536", "push", url, "main", env=owner)
        git(source, "switch", "-c", "fix/http")
        (source / "notes").write_text("after")
        git(source, "add", "notes")
        git(source, "commit", "-m", "add notes")
        git(source, "push", url, "fix/http", env=owner)
        branches = self.api("/repos/1/branches", "lab")["items"]
        self.assertEqual(
            {b["name"]: b["oid"] for b in branches},
            {name: git(source, "rev-parse", name) for name in ("main", "fix/http")},
        )
        git(self.root, "ls-remote", url, env=member, success=False)
        self.manage("grant", "lab/relay", "alex", "reader")
        self.verify_replay(branches)
        clone = self.root / "clone"
        git(self.root, "clone", url, str(clone), env=member)
        self.assertEqual((clone / "payload").read_bytes(), (source / "payload").read_bytes())
        self.assertEqual(git(clone, "show", "origin/fix/http:notes"), "after")
        git(clone, "push", "origin", "HEAD:refs/heads/topic", env=member, success=False)
        self.manage("grant", "lab/relay", "alex", "writer")
        git(clone, "push", "origin", "HEAD:refs/heads/topic", env=member)
        git(clone, "fetch", env=member)
        self.manage("revoke", "lab/relay", "alex")
        git(clone, "fetch", env=member, success=False)
        with self.assertRaises(HTTPError) as error:
            self.api("/repos/1/branches", "alex")
        self.assertEqual(error.exception.code, 404)
        self.assertIn("refs/heads/topic", git(source, "ls-remote", url, env=owner))
        public = self.root / "public"
        for visibility in ("public", "private"):
            self.api(
                "/repos/1/visibility",
                "lab",
                {
                    "visibility": visibility,
                    "confirm": "lab/relay",
                    "request_id": str(uuid4()),
                },
            )
            if visibility == "public":
                git(self.root, "clone", url, str(public))
                self.assertEqual(
                    (public / "payload").read_bytes(), (source / "payload").read_bytes()
                )
                git(public, "push", "origin", "HEAD:refs/heads/guest", success=False)
                git(public, "fetch")
        git(public, "fetch", success=False)
        git(self.root, "ls-remote", url, success=False)

    def test_restart_and_concurrent_retry_with_only_pending_list(self):
        self.api("/repos", "lab", {"name": "relay"})
        self.api(
            "/repos/1/visibility",
            "lab",
            {"visibility": "public", "confirm": "lab/relay", "request_id": str(uuid4())},
        )
        database = self.root / "platform.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON hosting_receipt
                WHEN NEW.endpoint='/api/v1/repos/1/forks'
                BEGIN SELECT RAISE(ABORT,'interrupt publication'); END""")
        with self.assertRaises(HTTPError) as failure:
            self.api("/repos/1/forks", "alex", {"name": "copy", "request_id": str(uuid4())})
        with failure.exception as error:
            self.assertEqual(error.code, 503)
        self.stop()
        self.assertTrue((self.root / "repos/2.git").is_dir())
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TRIGGER interrupt")
        self.start()
        self.assertEqual(self.api("/repos", "alex"), {"items": []})
        (pending,) = self.api("/account/forks", "alex")["items"]
        barrier = Barrier(3, timeout=5)

        def retry():
            barrier.wait()
            return self.api(
                f"/repos/{pending['source']['id']}/forks",
                "alex",
                {"name": pending["name"], "request_id": pending["request_id"]},
            )

        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = [pool.submit(retry) for _ in range(3)]
            self.assertEqual([future.result(timeout=8) for future in responses], [{"id": 2}] * 3)
        self.assertEqual(self.api("/account/forks", "alex")["items"], [])
        self.assertEqual(self.api("/repos/2", "alex")["visibility"], "private")

    def test_concurrent_issues_and_opposing_links(self):
        self.api("/repos", "lab", {"name": "relay"})
        self.manage("grant", "lab/relay", "alex", "writer")
        issues = "/repos/1/issues"
        ready = Barrier(2, timeout=5)

        def write(url, data):
            ready.wait()
            return self.api(url, "alex", data)

        def draft():
            return {"title": "Simultaneous", "body": "", "request_id": str(uuid4())}

        with ThreadPoolExecutor(max_workers=2) as pool:
            same = draft()
            first, second = pool.map(write, [issues] * 2, [same] * 2)
            self.assertEqual(first, second)
            created = pool.map(write, [issues] * 2, [draft(), draft()])
            self.assertEqual(sorted(row["number"] for row in created), [2, 3])
            self.assertEqual(len(self.api("/notifications?state=inbox", "lab")["items"]), 3)

            links = [
                pool.submit(
                    write,
                    f"{issues}/{source}/links",
                    {
                        "kind": "blocks",
                        "target": str(target),
                        "action": "add",
                        "request_id": str(uuid4()),
                    },
                )
                for source, target in [(1, 2), (2, 1)]
            ]
            successes = 0
            for result in links:
                try:
                    self.assertEqual(result.result(timeout=8), {"ok": True})
                    successes += 1
                except HTTPError as error:
                    with error:
                        self.assertEqual(error.code, 409)
                        self.assertEqual(json.load(error)["code"], "relationship_conflict")
            self.assertEqual(successes, 1)
        graph = [self.api(f"{issues}/{n}", "lab")["blocks"] for n in (1, 2)]
        self.assertIn(graph, [[[2], []], [[], [1]]])

    def verify_replay(self, branches):
        tips = {b["name"]: b["oid"] for b in branches}
        pull = {
            "base": "main",
            "head": "fix/http",
            "title": "Add notes",
            "body": "",
            "request_id": str(uuid4()),
        }
        comment = {
            "base_oid": tips["main"],
            "head_oid": tips["fix/http"],
            "body": "Confirmed.",
            "request_id": str(uuid4()),
        }
        path = "/repos/1/pulls"
        with ThreadPoolExecutor(max_workers=4) as pool:
            for route, author, data in (
                (path, "lab", pull),
                (path + "/1/threads", "alex", dict(comment, path="notes", side="new", line="1")),
                (path + "/1/comments", "alex", comment),
            ):
                replies = [pool.submit(self.api, route, author, data) for _ in range(4)]
                results = [reply.result(timeout=8) for reply in replies]
                self.assertEqual(results, [results[0]] * 4)
        self.assertEqual(len(self.api(path, "alex")["items"]), 1)
        self.assertEqual(self.api(path + "/1", "lab")["comments"], results[:1])
        self.assertEqual(len(self.api(path + "/1/threads", "lab")["items"]), 1)
        self.assertEqual(len(self.api("/notifications?state=inbox", "lab")["items"]), 2)
