import base64
import hashlib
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
        database = self.root / "format-2/platform.sqlite3"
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

    def test_retained_rule_protects_only_the_missing_branch(self):
        url = self.api("/repos", "lab", {"name": "relay"})["clone_url"]
        source = self.root / "source"
        bare = self.root / "repos/1.git"
        env = self.users["lab"]
        git(self.root, "init", "-b", "release", str(source))
        git(source, "commit", "--allow-empty", "-m", "base")
        git(source, "push", url, "release", env=env)
        self.api(
            "/repos/1/merge-policy",
            "lab",
            dict(
                branch="release",
                protected="true",
                approvals="1",
                checks="",
                queue_only="false",
                version="0",
                request_id=str(uuid4()),
            ),
        )
        git(bare, "update-ref", "-d", "refs/heads/release")
        git(source, "push", url, "release", env=env, success=False)
        self.assertEqual(git(bare, "for-each-ref", "refs/heads"), "")
        git(source, "push", url, "HEAD:refs/heads/release/next", env=env)
        self.assertEqual(git(bare, "rev-parse", "release/next"), git(source, "rev-parse", "HEAD"))

    def test_protected_push_aliases_hidden_evidence_and_concurrent_merge_replay(self):
        repo = self.api("/repos", "lab", {"name": "relay"})
        url = repo["clone_url"]
        env = self.users["lab"]
        source = self.root / "source"
        bare = self.root / "repos/1.git"
        git(self.root, "init", "-b", "main", str(source))
        (source / "payload").write_text("original")
        git(source, "add", "payload")
        git(source, "commit", "-m", "base")
        git(source, "push", url, "main", env=env)
        base = git(source, "rev-parse", "HEAD")
        self.api(
            "/repos/1/merge-policy",
            "lab",
            dict(
                branch="main",
                protected="true",
                approvals="0",
                checks="",
                queue_only="false",
                version="0",
                request_id=str(uuid4()),
            ),
        )
        for name in ("first", "last"):
            self.api("/repos/1/rename", "lab", dict(name=name, request_id=str(uuid4())))
        (source / "payload").write_text("change")
        git(source, "commit", "-am", "topic")
        head = git(source, "rev-parse", "HEAD")

        def recent():
            return self.api("/recent", "lab")["items"][0]["change"]

        first = recent()
        self.assertEqual(first["kind"], "push")
        for name in ("relay", "first", "last"):
            remote = url.replace("relay", name)
            git(source, "push", remote, "HEAD:main", env=env, success=False)
            git(source, "push", remote, ":main", env=env, success=False)
            self.assertEqual(git(bare, "rev-parse", "main"), base)
        self.assertEqual(recent(), first)
        git(source, "push", url, "HEAD:main", "HEAD:refs/heads/mainline", env=env, success=False)
        mixed = recent()
        self.assertNotEqual(mixed, first)
        self.assertEqual(mixed["kind"], "push")
        self.assertEqual(git(bare, "rev-parse", "main"), base)
        self.assertEqual(git(bare, "rev-parse", "mainline"), head)
        for name in ("refs/git-platform", "refs/git-platform/merges/1/result"):
            git(source, "push", url, "HEAD:" + name, env=env, success=False)
        self.assertEqual(git(bare, "for-each-ref", "refs/git-platform"), "")
        self.assertEqual(recent(), mixed)
        last = mixed
        for update in (
            "HEAD:refs/tags/test",
            ":refs/tags/test",
            "+HEAD~:mainline",
            "HEAD:mainline",
        ):
            git(source, "push", url, update, env=env)
            change = recent()
            self.assertEqual(change["kind"], "push")
            self.assertNotEqual(last, change)
            last = change
        self.api(
            "/repos/1/pulls",
            "lab",
            dict(base="main", head="mainline", title="Land", body="", request_id=str(uuid4())),
        )
        command = dict(
            generation="1", method="squash", base_oid=base, head_oid=head, request_id=str(uuid4())
        )
        barrier = Barrier(3, timeout=5)

        def submit():
            barrier.wait()
            return self.api("/repos/1/pulls/1/merge", "lab", command)

        with ThreadPoolExecutor(max_workers=3) as workers:
            results = [workers.submit(submit) for _ in range(3)]
            self.assertEqual([future.result(timeout=8) for future in results], [{"id": 1}] * 3)
        result = self.api("/repos/1/merges/1", "lab")["result"]
        self.assertTrue(result["verified"])
        self.assertEqual(recent()["kind"], "merge")
        self.assertEqual(git(bare, "rev-parse", "main"), result["oid"])
        self.assertEqual(git(bare, "rev-parse", "refs/git-platform/merges/1/source"), head)
        self.assertNotIn("refs/git-platform", git(source, "ls-remote", url, env=env))
        auth = base64.b64encode(("lab:" + env["TOKEN"]).encode()).decode()
        request = Request(
            url + "/info/refs?service=git-receive-pack", headers={"Authorization": "Basic " + auth}
        )
        with self.http.open(request, timeout=5) as response:
            output = response.read()
        self.assertIn((result["oid"] + " refs/heads/main").encode(), output)
        self.assertNotIn(b"refs/git-platform", output)
        git(self.root, "clone", url, "clone", env=env)
        self.assertEqual((self.root / "clone/payload").read_text(), "change")
        git(source, "push", url, ":refs/git-platform/merges/1/source", env=env, success=False)
        self.assertEqual(git(bare, "rev-parse", "refs/git-platform/merges/1/source"), head)

    def test_restart_with_durable_intent_and_interrupted_sql_completion(self):
        repo = self.api("/repos", "lab", {"name": "relay"})
        source = self.root / "source"
        bare = self.root / "repos/1.git"
        git(self.root, "init", "-b", "main", str(source))
        git(source, "commit", "--allow-empty", "-m", "base")
        base = git(source, "rev-parse", "HEAD")
        (source / "file").write_text("topic")
        git(source, "add", "file")
        git(source, "commit", "-m", "topic")
        head = git(source, "rev-parse", "HEAD")
        git(
            source,
            "push",
            repo["clone_url"],
            "HEAD:refs/heads/topic",
            *(f"{base}:refs/heads/base-{n}" for n in range(1, 5)),
            env=self.users["lab"],
        )
        # Abrupt exit bypasses Python finalizers and transaction cleanup.
        # Inject only in a disposable process pointing at the on-disk database.
        script = """
import django, os
django.setup()
from django.test import Client
from django.contrib.auth.models import User
from hosting import merges
from hosting.publication import Publication

def stop(*args, **kwargs):
    os._exit(71)

where=os.environ["BOUNDARY"]
if where in ("prepare","publish"):
    setattr(Publication,where,stop)
else:
    setattr(merges,where,stop)
client=Client(HTTP_HOST="127.0.0.1:8000")
client.force_login(User.objects.get(username="lab"))
client.post(os.environ["ROUTE"],data=os.environ["PAYLOAD"],content_type="application/json")
"""
        with closing(sqlite3.connect(self.root / "format-2/platform.sqlite3")) as db:
            for n, boundary in enumerate(("prepare", "publish", "resolve", "log"), 1):
                target = f"base-{n}"
                self.api(
                    "/repos/1/pulls",
                    "lab",
                    dict(base=target, head="topic", title="Test", body="", request_id=str(uuid4())),
                )
                path = f"/repos/1/pulls/{n}/merge"
                data = dict(
                    generation="1",
                    method="merge",
                    base_oid=base,
                    head_oid=head,
                    request_id=str(uuid4()),
                )
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=dict(
                        self.env,
                        DJANGO_SETTINGS_MODULE="hosting.settings",
                        BOUNDARY=boundary,
                        ROUTE="/api/v1" + path,
                        PAYLOAD=json.dumps(data),
                    ),
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 71)
                status, candidate = db.execute(
                    "SELECT status,candidate_oid FROM hosting_mergeattempt WHERE id=?", (n,)
                ).fetchone()
                self.assertEqual(status, "waiting" if boundary == "prepare" else "publishing")
                self.assertEqual(
                    db.execute(
                        "SELECT state FROM hosting_pulllifecycle WHERE pull_id=?", (n,)
                    ).fetchone(),
                    ("open",),
                )
                published = boundary in ("resolve", "log")
                self.assertEqual(git(bare, "rev-parse", target), candidate if published else base)
                expected = "merged" if published else "failed"
                result = self.manage("reconcile_merges", "1")
                self.assertIn(f"attempt {n}: {expected}", result)
                self.assertEqual(self.api(path, "lab", data), {"id": n})
                self.assertEqual(self.api(f"/repos/1/merges/{n}", "lab")["status"], expected)
                self.assertEqual(git(bare, "rev-parse", target), candidate if published else base)
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM hosting_audit WHERE action='Merge pull request'"
                ).fetchone(),
                (2,),
            )

    def test_chunked_files_and_concurrent_last_quota_slot(self):
        self.api("/repos", "lab", {"name": "relay"})
        bare = self.root / "repos/1.git"
        tree = git(bare, "hash-object", "-w", "-t", "tree", os.devnull)
        oid = git(bare, "commit-tree", tree, "-m", "snapshot")
        git(bare, "tag", "v1", oid)
        self.api(
            "/repos/1/releases",
            "lab",
            dict(
                tag="v1",
                oid=oid,
                title="One",
                notes="",
                visibility="private",
                request_id=str(uuid4()),
            ),
        )
        self.api("/repos/1/issues", "lab", dict(title="Upload", body="", request_id=str(uuid4())))
        database = self.root / "format-2/platform.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("""INSERT INTO hosting_pull(repo_id,number,author_id,request_id,title,body,base,head,created_at)
                          VALUES(1,1,1,hex(randomblob(16)),'PR','','main','topic',CURRENT_TIMESTAMP)""")
        paths = {
            "issues/1/attachments": dict(target="issue", target_id="1"),
            "pulls/1/attachments": dict(target="pull", target_id="1"),
            "releases/1/assets": dict(visibility="private"),
            "packages": dict(
                visibility="private", name="relay", version="1", kind="tag", ref="v1", oid=oid
            ),
        }

        def upload(path, body, request_id, *, fixed_length=None):
            metadata = dict(
                request_id=request_id,
                filename="file.bin",
                size=str(len(body)),
                sha256=hashlib.sha256(body).hexdigest(),
                **paths[path],
            )
            encoded = base64.urlsafe_b64encode(json.dumps(metadata).encode()).decode().rstrip("=")
            headers = {
                "Authorization": "Bearer " + self.users["lab"]["TOKEN"],
                "Content-Type": "application/octet-stream",
                "X-Upload-Metadata": encoded,
            }
            if fixed_length is not None:
                headers["Content-Length"] = fixed_length
            with closing(HTTPConnection(self.origin.removeprefix("http://"), timeout=15)) as client:
                chunks = (body[i : i + 65536] for i in range(0, len(body), 65536))
                client.request(
                    "POST",
                    "/api/v1/repos/1/" + path,
                    headers=headers,
                    body=chunks if fixed_length is None else body,
                    encode_chunked=fixed_length is None,
                )
                with client.getresponse() as response:
                    return response.status, json.load(response)

        maximum = bytes(16 * 1024**2)
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(upload(path, maximum + b"x", str(uuid4()))[0], 413)
                status, receipt = upload(path, maximum, str(uuid4()))
                self.assertEqual(status, 200, receipt)
                self.assertEqual(set(receipt), {"id"})
        path = "issues/1/attachments"
        with closing(sqlite3.connect(database)) as db, db:
            # Leave one slot for a replay race and one for distinct writers.
            db.execute("PRAGMA foreign_keys=ON")
            db.executemany(
                """INSERT INTO hosting_storedfile
                (author_id,repo_id,issue_id,target,filename,size,sha256,media,created_at)
                VALUES(1,1,1,'issue','seed',1,?,'other',CURRENT_TIMESTAMP)""",
                [(hashlib.sha256(b"x").hexdigest(),)] * (4096 - 4 - 2),
            )
            db.execute(
                "INSERT INTO hosting_filecontent SELECT id,x'78' FROM hosting_storedfile WHERE filename='seed'"
            )

        def race(ids):
            start = Barrier(3, timeout=5)

            def write(identifier):
                start.wait()
                return upload(path, b"x", identifier)

            with ThreadPoolExecutor(max_workers=3) as workers:
                futures = [workers.submit(write, identifier) for identifier in ids]
                return [future.result(timeout=20) for future in futures]

        original = str(uuid4())
        self.assertEqual(race([original] * 3), [(200, {"id": 4095})] * 3)
        self.assertEqual(
            sorted(status for status, _ in race([str(uuid4()) for _ in range(3)])), [200, 413, 413]
        )
        self.assertEqual(upload(path, b"x", original), (200, {"id": 4095}))
        self.assertEqual(upload(path, b"x", original, fixed_length="0001"), (200, {"id": 4095}))
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM hosting_storedfile").fetchone(), (4096,)
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM hosting_filecontent").fetchone(), (4096,)
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_concurrent_contribution_replay_and_moderation(self):
        self.api("/repos", "lab", {"name": "relay"})
        self.manage("grant", "lab/relay", "alex", "reader")
        path = "/repos/1/integrations/contributions"
        ready = Barrier(2, timeout=5)

        def write(url, user, payload):
            ready.wait()
            return self.api(url, user, payload)

        proposal = dict(
            kind="issue",
            tool="formatter",
            title="Fix",
            body="details",
            visibility="private",
            visibility_version="0",
            version="0",
            request_id=str(uuid4()),
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(write, [path] * 2, ["alex"] * 2, [proposal] * 2))
            self.assertEqual(replies, [{"id": 1}] * 2)
            decision = dict(decision="accept", request_id=str(uuid4()))
            replies = list(pool.map(write, [path + "/1/decide"] * 2, ["lab"] * 2, [decision] * 2))
            self.assertEqual(replies, [{"ok": True}] * 2)
            self.assertEqual(len(self.api("/repos/1/issues", "lab")["items"]), 1)
            self.assertEqual(len(self.api("/notifications?state=inbox", "lab")["items"]), 1)
            self.api(path, "alex", dict(proposal, request_id=str(uuid4())))
            decisions = [
                pool.submit(
                    write, path + "/2/decide", user, dict(decision=choice, request_id=str(uuid4()))
                )
                for user, choice in (("lab", "accept"), ("alex", "reject"))
            ]
            outcomes = []
            for future in decisions:
                try:
                    outcomes.append(future.result(timeout=8))
                except HTTPError as error:
                    with error:
                        self.assertEqual(error.code, 409)
                        outcomes.append(json.load(error)["code"])
            self.assertCountEqual(outcomes, [{"ok": True}, "contribution_decided"])
        state = self.api(path + "/2", "lab")["state"]
        self.assertIn(state, ("accepted", "rejected"))
        self.assertEqual(
            len(self.api("/repos/1/issues", "lab")["items"]), 2 if state == "accepted" else 1
        )

    def test_concurrent_advice_retries_commit_once_and_survive_disabled_restart(self):
        self.stop()
        self.env["GIT_PLATFORM_REVIEW_ROUTES"] = "openai-codex"
        self.start()
        repo = self.api("/repos", "lab", {"name": "relay"})
        self.manage("grant", "lab/relay", "alex", "reader")
        source = self.root / "source"
        git(self.root, "init", "-b", "main", str(source))
        git(source, "commit", "--allow-empty", "-m", "base")
        base = git(source, "rev-parse", "HEAD")
        git(source, "switch", "-c", "topic")
        (source / "notes").write_text("Check this.")
        git(source, "add", "notes")
        git(source, "commit", "-m", "change")
        head = git(source, "rev-parse", "HEAD")
        git(source, "push", repo["clone_url"], "main", "topic", env=self.users["lab"])
        self.api(
            "/repos/1/pulls",
            "lab",
            dict(base="main", head="topic", title="Notes", body="", request_id=str(uuid4())),
        )
        policy = "/repos/1/advice-policy"
        history = "/repos/1/pulls/1/advice"
        change = dict(version="0", routes="openai-codex", request_id=str(uuid4()))
        share = dict(
            actor="alex",
            visibility_version="0",
            version="1",
            generation="1",
            base_oid=base,
            head_oid=head,
            route="openai-codex",
            model="example",
            body="Check this.",
            request_id=str(uuid4()),
        )
        barrier = Barrier(3, timeout=5)

        def write(path, user, data):
            barrier.wait()
            return self.api(path, user, data)

        with ThreadPoolExecutor(max_workers=3) as workers:
            for path, user, data, expected in (
                (policy, "lab", change, {"ok": True}),
                (history, "alex", share, {"id": 1}),
            ):
                attempts = [workers.submit(write, path, user, data) for _ in range(3)]
                self.assertEqual(
                    [attempt.result(timeout=8) for attempt in attempts], [expected] * 3
                )
        self.assertEqual(self.api(policy, "lab")["version"], 1)
        self.stop()
        del self.env["GIT_PLATFORM_REVIEW_ROUTES"]
        self.start()
        self.assertEqual(self.api(policy, "lab")["available"], [])
        self.assertEqual(self.api(policy, "lab", change), {"ok": True})
        self.assertEqual(self.api(history, "alex", share), {"id": 1})
        self.assertEqual(len(self.api(history, "lab")["items"]), 1)

    def test_concurrent_pin_orders_and_lost_receipt(self):
        for n in range(1, 13):
            self.api("/repos", "lab", {"name": f"rep-{n}"})
            self.api(
                f"/repos/{n}/visibility",
                "lab",
                dict(visibility="public", confirm=f"lab/rep-{n}", request_id=str(uuid4())),
            )
            self.api(f"/repos/{n}/star", "alex", dict(state="starred", request_id=str(uuid4())))
        barrier = Barrier(2, timeout=5)

        def save(order):
            payload = dict(
                ids=",".join(map(str, order)),
                confirm="public",
                version="0",
                request_id=str(uuid4()),
            )
            barrier.wait()
            try:
                self.assertEqual(self.api("/account/pins", "alex", payload), {"ok": True})
                return payload
            except HTTPError as error:
                with error:
                    self.assertEqual(error.code, 409)
                    self.assertEqual(json.load(error)["code"], "pins_changed")

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(save, [range(1, 13), range(12, 0, -1)]))
        self.assertEqual(results.count(None), 1)
        saved = next(result for result in results if result)
        editor = self.api("/account/pins", "alex")
        self.assertEqual(editor["version"], 1)
        self.assertEqual(
            [r["id"] for r in editor["items"]], list(map(int, saved["ids"].split(",")))
        )
        self.api(
            "/account/pins", "alex", dict(ids="", confirm="", version="1", request_id=str(uuid4()))
        )
        self.assertEqual(self.api("/account/pins", "alex", saved), {"ok": True})
        self.assertEqual(self.api("/account/pins", "alex"), {"version": 2, "items": []})

    def test_abrupt_proposal_exit_and_public_smart_http_recovery(self):
        repo = self.api("/repos", "lab", {"name": "relay"})
        upstream = repo["clone_url"]
        bare = self.root / "repos/1.git"
        work = self.root / "work"
        git(self.root, "init", "-b", "main", work)
        git(work, "commit", "--allow-empty", "-m", "base")
        base = git(work, "rev-parse", "HEAD")
        git(work, "push", upstream, "main", env=self.users["lab"])

        def write(path, user="lab", **data):
            return self.api("/repos/1/" + path, user, {"request_id": str(uuid4()), **data})

        write("visibility", visibility="public", confirm="lab/relay")
        write("community", outside="true", version="0")
        write("forks", "alex", name="hidden-copy")
        remote = self.api("/repos/2", "alex")["clone_url"]
        # The subprocess uses the same disposable database as the loopback
        # host. Abrupt exit leaves neither Python cleanup nor transaction hooks.
        script = """
import django, json, os
django.setup()
from django.test import Client
from django.contrib.auth.models import User
from hosting import proposal_store
from hosting.models import Receipt
from hosting.publication import Publication
where=os.environ["BOUNDARY"]
original=Publication.run
def run(self,*args,**kwargs):
    result=original(self,*args,**kwargs)
    if args[0]==where:
        os._exit(71)
    return result
Publication.run=run
if where=="receipt":
    Receipt.save=lambda *args,**kwargs: os._exit(71)
if where=="import":
    original_recover=proposal_store.recover
    def recover(work):
        if work.repo.proposalrevision_set.filter(pack__isnull=False).exists():
            os._exit(71)
        original_recover(work)
    proposal_store.recover=recover
client=Client(HTTP_HOST="127.0.0.1")
client.force_login(User.objects.get(username="alex"))
client.post("/api/v1/repos/1/fork-pulls",data=os.environ["PAYLOAD"],content_type="application/json")
"""
        with closing(sqlite3.connect(self.root / "format-2/platform.sqlite3")) as db:
            for n, boundary in enumerate(("receipt", "import", "index-pack", "update-ref"), 1):
                (work / "test").write_text(boundary)
                git(work, "add", "test")
                git(work, "commit", "-m", boundary)
                head = git(work, "rev-parse", "HEAD")
                git(work, "push", remote, "main", env=self.users["alex"])
                data = dict(
                    source_id="2",
                    base="main",
                    head="main",
                    base_oid=base,
                    head_oid=head,
                    generation="0",
                    visibility_version="1",
                    source_visibility_version="0",
                    upstream_name="relay",
                    title="Contribution",
                    body="",
                    confirm="publish-history",
                    request_id=str(uuid4()),
                )
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    timeout=15,
                    env=dict(
                        self.env,
                        DJANGO_SETTINGS_MODULE="hosting.settings",
                        BOUNDARY=boundary,
                        PAYLOAD=json.dumps(data),
                    ),
                )
                self.assertEqual(result.returncode, 71, boundary)
                name = f"refs/git-platform/proposals/{n}/1"
                if boundary in ("receipt", "import"):
                    git(bare, "cat-file", "-e", head, success=False)
                if boundary == "receipt":
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM hosting_pull").fetchone(), (0,)
                    )
                else:
                    size, digest, pack = db.execute(
                        "SELECT size,sha256,pack FROM hosting_proposalrevision WHERE pack IS NOT NULL"
                    ).fetchone()
                    self.assertEqual(size, len(pack))
                    self.assertEqual(hashlib.sha256(pack).hexdigest(), digest)
                    self.assertFalse(self.api(f"/repos/1/pulls/{n}", "alex")["fork"]["ready"])
                self.assertEqual(
                    write("fork-pulls", "alex", **data), dict(number=n, generation=1, head_oid=head)
                )
                if boundary == "update-ref":
                    self.assertEqual(git(bare, "rev-parse", name), head)
                if boundary == "index-pack":
                    # All writers, including ordinary pushes, must reconcile.
                    git(work, "push", upstream, f"{base}:refs/heads/another", env=self.users["lab"])
                else:
                    self.manage("reconcile_proposals", "1")
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM hosting_proposalrevision WHERE pack IS NOT NULL"
                    ).fetchone(),
                    (0,),
                )
                self.assertEqual(git(work, "ls-remote", upstream, name), head + "\t" + name)
                git(work, "push", upstream, ":" + name, env=self.users["lab"], success=False)
                git(work, "push", upstream, f"+{base}:{name}", env=self.users["lab"], success=False)
                self.assertEqual(git(bare, "rev-parse", name), head)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        git(self.root, "init", "-b", "main", "fresh")
        git(self.root / "fresh", "fetch", upstream, name)
        self.assertEqual(git(self.root / "fresh", "rev-parse", "FETCH_HEAD"), head)
        self.assertEqual(git(bare, "rev-parse", "main"), base)
        self.assertNotIn("hidden-copy", git(work, "ls-remote", upstream))
        self.assertNotIn("refs/git-platform/merges", git(work, "ls-remote", upstream))
