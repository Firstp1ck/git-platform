import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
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
                (path + "/1/comments", "alex", comment),
            ):
                replies = [pool.submit(self.api, route, author, data) for _ in range(4)]
                results = [reply.result(timeout=8) for reply in replies]
                self.assertEqual(results, [results[0]] * 4)
        self.assertEqual(len(self.api(path, "alex")["items"]), 1)
        self.assertEqual(self.api(path + "/1", "lab")["comments"], results[:1])
