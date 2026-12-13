"""Real Git, Waitress and SQLite, with no dependency on the gp client."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

from . import test_transport
from .base import git


class GatewayTests(unittest.TestCase):
    manage = test_transport.SmartHTTPTests.manage
    start = test_transport.SmartHTTPTests.start
    stop = test_transport.SmartHTTPTests.stop
    api = test_transport.SmartHTTPTests.api

    def setUp(self):
        test_transport.SmartHTTPTests.setUp(self)
        self.project = "/repos/1"
        self.api("/repos", "lab", {"name": "garden"})
        self.api(
            self.project + "/visibility",
            "lab",
            dict(visibility="public", confirm="lab/garden", request_id=str(uuid4())),
        )
        self.checkout = self.root / "author"
        self.remote = self.origin + "/git/lab/garden.git"
        git(self.root, "init", "-b", "main", self.checkout)
        self.commit("guide", "Original")
        git(self.checkout, "push", self.remote, "main", env=self.users["lab"])
        self.original = self.root / "original"
        git(self.root, "clone", self.remote, self.original)
        self.stop()
        self.manage("enable_hybrid")
        self.manage("enable_hybrid")
        self.start()
        self.remote = self.origin + "/git/lab/garden.git"
        git(self.original, "remote", "set-url", "origin", self.remote)
        self.change("mode", mode="hybrid", name="lab/garden", seal="")
        self.sid = self.change("create", name="Release", base="main")
        self.space = self.project + "/spaces/" + self.sid
        self.change("invite", self.sid, user="alex", team="", role="contributor")
        self.private = self.api(self.space, "alex")["clone_url"]
        self.credential = dict(self.users["alex"], TOKEN=self.issue())
        self.checkout = self.root / "working"
        git(
            self.root,
            "clone",
            "-c",
            "credential.useHttpPath=true",
            self.private,
            self.checkout,
            env=self.credential,
        )
        git(self.checkout, "switch", "-c", "candidate")
        git(self.checkout, "push", "-u", "origin", "candidate", env=self.credential)

    def issue(self):
        http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        csrf = ""

        def send(path, data=None):
            req = Request(
                self.origin + "/api/v1" + path,
                data=json.dumps(data).encode() if data else None,
                headers={
                    "Content-Type": "application/json",
                    "Origin": self.origin,
                    "X-CSRFToken": csrf,
                },
            )
            with http.open(req, timeout=5) as response:
                return json.load(response)

        csrf = send("/session")["csrf"]
        csrf = send("/login", dict(username="alex", password="test-password"))["csrf"]
        return send(
            self.space + "/tokens",
            dict(
                password="test-password",
                issuance_id=str(uuid4()),
                scope="write",
                version=self.version(),
            ),
        )["token"]

    def version(self):
        return str(self.api(self.space, "alex")["version"])

    def change(self, action, sid="", actor="lab", **values):
        plan = self.api(
            self.project + "/space-preview",
            actor,
            dict(action=action, space=sid, input=json.dumps(values)),
        )
        return self.api(
            self.project + "/space-confirm",
            actor,
            dict(plan=plan["plan"], sha256=plan["sha256"], request_id=str(uuid4())),
        )["space"]

    def commit(self, name, body):
        path = self.checkout / name
        if body is None:
            path.unlink()
        else:
            path.write_text(body + "\n")
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-m", "Confidential message")
        return git(self.checkout, "rev-parse", "HEAD")

    def status(self):
        return self.api(self.space + "/status", "alex")["items"][0]

    def push(self, success=True):
        git(self.checkout, "push", env=self.credential, success=success)

    def rule(self):
        self.change(
            "rule",
            self.sid,
            branch="candidate",
            base="main",
            paths=["guide"],
            pushers=["alex"],
            additions=False,
            deletions=False,
        )
        self.change("consent", self.sid, actor="alex", token_id="1")

    def test_private_and_public(self):
        git(self.root, "ls-remote", self.private, env=self.users["alex"], success=False)
        self.rule()
        draft = self.commit("draft", "Never public")
        self.commit("draft", None)
        (self.checkout / "attachment").write_bytes(os.urandom(128 * 1024))
        self.commit("budget", "Do not publish")
        tip = self.commit("guide", "Public edit")
        git(self.checkout, "-c", "http.postBuffer=65536", "push", env=self.credential)
        status = self.status()
        self.assertEqual(status["state"], "published", status)
        self.assertEqual(status["oid"], tip)
        self.assertEqual(git(self.checkout, "rev-parse", "origin/candidate"), tip)
        git(self.original, "fetch")
        self.assertEqual(git(self.original, "show", status["public_oid"] + ":guide"), "Public edit")
        public = next((self.root / "hybrid").glob("*.git"))
        objects = git(
            public, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
        ).splitlines()
        for secret in (draft, tip, git(self.checkout, "rev-parse", "HEAD:budget")):
            self.assertNotIn(secret, objects)
            git(self.original, "fetch", "origin", secret, env=self.users["lab"], success=False)
        self.commit("notes", "For team only")
        self.push()
        self.assertEqual(self.status()["state"], "unchanged")
        self.assertEqual(
            objects,
            git(
                public, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines(),
        )
        tip = self.commit("guide", "Second edit")
        self.push()
        second = self.status()
        self.assertEqual(second["state"], "published")
        self.assertEqual(status["pull"], second["pull"])
        self.assertEqual(git(public, "rev-parse", second["public_oid"] + "^"), status["public_oid"])
        self.assertEqual(
            self.api(self.project + "/pulls/" + str(second["pull"]), "lab")["state"], "open"
        )
        pins = dict(
            base_oid=git(self.checkout, "rev-parse", "main"), head_oid=tip, version=self.version()
        )
        number = self.api(
            self.space + "/pulls",
            "alex",
            dict(
                **pins,
                base="main",
                head="candidate",
                title="Private",
                body="",
                request_id=str(uuid4()),
            ),
        )["number"]
        path = self.space + "/pulls/" + str(number)
        self.assertIn("budget", self.api(path, "alex")["files"])
        for action in ("approve", "merge"):
            self.api(
                path + "/actions",
                "lab",
                dict(**pins, generation="1", action=action, body="", request_id=str(uuid4())),
            )
        self.assertEqual(self.api(path, "alex")["state"], "merged")
        self.commit("budget", None)
        self.commit("guide", "Should hold")
        self.push()
        self.assertEqual(self.status()["state"], "held")
        self.assertFalse(self.api(self.space, "lab")["rules"][0]["active"])
        self.stop()
        self.manage("reconcile_spaces", "1")
        self.manage("disarm_spaces")
        self.manage("disarm_spaces")
        with closing(sqlite3.connect(self.root / "format-2/platform.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT sealed FROM hosting_space").fetchone(), (1,))

    def test_public_scope_and_managed_merge(self):
        author = self.root / "author"
        git(author, "switch", "-c", "docs")
        (author / "intro").write_text("Public")
        git(author, "add", "intro")
        git(author, "commit", "-m", "Public intro")
        git(author, "push", self.remote, "docs", env=self.users["lab"], success=False)
        self.change("scope", branches=["docs"], paths=["intro"])
        git(author, "push", self.remote, "docs", env=self.users["lab"])
        (author / "extra").write_text("Excluded")
        git(author, "add", "extra")
        git(author, "commit", "-m", "Excluded")
        hidden = git(author, "rev-parse", "HEAD:extra")
        git(author, "rm", "extra")
        git(author, "commit", "-m", "Removed")
        git(author, "push", self.remote, "docs", env=self.users["lab"], success=False)
        public = next((self.root / "hybrid").glob("*.git"))
        git(public, "cat-file", "-t", hidden, success=False)
        self.rule()
        self.commit("guide", "For publication")
        self.push()
        status = self.status()
        pull = self.project + "/pulls/" + str(status["pull"])
        self.api(
            pull + "/merge",
            "lab",
            dict(
                generation="1",
                base_oid=git(public, "rev-parse", "main"),
                head_oid=status["public_oid"],
                method="merge",
                request_id=str(uuid4()),
            ),
        )
        self.assertEqual(self.api(pull, "lab")["state"], "merged")
        self.assertEqual(git(public, "show", "main:guide"), "For publication")
        self.assertFalse(self.api(self.space, "lab")["rules"][0]["active"])
        git(public, "fsck", "--strict")

    def database(self, sql):
        with closing(sqlite3.connect(self.root / "format-2/platform.sqlite3", timeout=4)) as db, db:
            return db.execute(sql).fetchall()

    def test_reconcile_interrupted_managed_merge(self):
        self.interrupt_merge(pending=False)

    def test_reconcile_managed_merge_before_pending_export(self):
        self.interrupt_merge(pending=True)

    def interrupt_merge(self, *, pending):
        self.rule()
        self.commit("guide", "Published")
        self.push()
        status = self.status()
        public = next((self.root / "hybrid").glob("*.git"))
        pull = self.project + "/pulls/" + str(status["pull"])
        self.database("""CREATE TRIGGER stop_merge BEFORE UPDATE ON hosting_mergeattempt
            WHEN NEW.status='merged' BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(HTTPError) as failure:
            self.api(
                pull + "/merge",
                "lab",
                dict(
                    generation="1",
                    base_oid=git(public, "rev-parse", "main"),
                    head_oid=status["public_oid"],
                    method="merge",
                    request_id=str(uuid4()),
                ),
            )
        self.assertEqual(failure.exception.code, 503)
        candidate = git(public, "rev-parse", "main")
        attempts = "SELECT status, candidate_oid FROM hosting_mergeattempt"
        self.assertEqual(self.database(attempts), [("publishing", candidate)])
        self.database("DROP TRIGGER stop_merge")
        if pending:
            self.database(
                "UPDATE hosting_mergeattempt SET status='recovery_required', reason='Interrupted'"
            )
            tip = self.commit("guide", "Later private edit")
            self.push()
            self.assertEqual(self.status()["state"], "pending")
        self.restart()
        self.assertEqual(self.database(attempts), [("merged", candidate)])
        self.assertFalse(self.database("SELECT 1 FROM hosting_hybridmerge"))
        self.assertEqual(git(public, "rev-parse", "main"), candidate)
        self.assertEqual(git(public, "show", "main:guide"), "Published")
        if pending:
            self.assertEqual(self.status()["state"], "held")
            self.assertEqual(self.status()["oid"], tip)
            git(public, "cat-file", "-t", tip, success=False)

    def restart(self):
        self.stop()
        self.manage("reconcile_spaces", "1")
        self.manage("reconcile_spaces", "1")
        self.start()
        self.private = self.api(self.space, "alex")["clone_url"]
        git(self.checkout, "remote", "set-url", "origin", self.private)

    def test_recovery_from_real_interrupted_boundaries(self):
        self.rule()
        public = next((self.root / "hybrid").glob("*.git"))
        for index, (when, expected) in enumerate(
            [
                ("NEW.state='pending' AND OLD.state='receiving'", "receiving"),
                ("NEW.state='authorized'", "pending"),
                ("NEW.state='installed'", "authorized"),
                ("NEW.state='published'", "installed"),
            ]
        ):
            self.database(f"""CREATE TRIGGER interrupt BEFORE UPDATE ON hosting_gatewayupdate
                WHEN {when} BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
            new = self.commit("guide", f"Version {index}")
            self.push(success=expected != "receiving")
            state, private_oid, prepared = self.database(
                "SELECT state,oid,public_oid FROM hosting_gatewayupdate ORDER BY id DESC LIMIT 1"
            )[0]
            self.assertEqual((state, private_oid), (expected, new))
            if prepared and expected == "pending":
                git(public, "cat-file", "-t", prepared, success=False)
            self.database("DROP TRIGGER interrupt")
            self.restart()
            status = self.status()
            self.assertEqual(status["state"], "published", status)
            if prepared:
                self.assertEqual(status["public_oid"], prepared)
            self.assertEqual(status["pull"], 1)
            self.assertEqual(
                git(public, "show", status["public_oid"] + ":guide"), f"Version {index}"
            )
            self.assertEqual(
                git(public, "rev-list", "--count", status["public_oid"], "^main"), str(index + 1)
            )

    def test_pending_export_can_be_revoked_after_private_acceptance(self):
        import fcntl

        self.rule()
        public = next((self.root / "hybrid").glob("*.git"))
        before = git(public, "show-ref")
        self.commit("guide", "Stop before authorization")
        with (self.root / "repos/.writer-1.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.push()
            self.assertEqual(self.status()["state"], "pending")
        self.change("remove", self.sid, user="alex")
        git(self.root, "ls-remote", self.private, env=self.credential, success=False)
        self.manage("reconcile_spaces", "1")
        self.assertEqual(self.api(self.space + "/status", "lab")["items"][0]["state"], "held")
        self.assertEqual(git(public, "show-ref"), before)

    def test_consent_loss_and_conflicting_public_base(self):
        self.change("scope", branches=["main"], paths=["guide"])
        self.change(
            "rule",
            self.sid,
            branch="candidate",
            base="main",
            paths=["guide"],
            pushers=["alex"],
            additions=False,
            deletions=False,
        )
        self.commit("guide", "A private change")
        self.push(success=False)
        git(self.checkout, "fetch", env=self.credential)
        self.change("consent", self.sid, actor="alex", token_id="1")
        author = self.root / "author"
        (author / "guide").write_text("A public change")
        git(author, "commit", "-am", "Public change")
        git(author, "push", self.remote, "main", env=self.users["lab"])
        self.push()
        self.assertEqual(self.status()["state"], "held")
        self.assertEqual(self.database("SELECT count(*) FROM hosting_pull"), [(0,)])
        private = next((self.root / "spaces").glob("*.git"))
        private.rename(private.with_suffix(".offline"))
        git(self.root, "ls-remote", self.private, env=self.credential, success=False)
        self.assertFalse(private.exists())

    def test_no_cross_space_history_or_batches(self):
        private_tip = self.commit("guide", "Confidential")
        self.push()
        self.change("scope", branches=["candidate"], paths=["guide"])
        git(self.checkout, "push", self.remote, "candidate", env=self.users["lab"], success=False)
        public = next((self.root / "hybrid").glob("*.git"))
        git(public, "cat-file", "-t", private_tip, success=False)
        other = self.change("create", name="Separate audience", base="main")
        self.change("invite", other, user="alex", team="", role="contributor")
        self.space = self.project + "/spaces/" + other
        credential = dict(self.users["alex"], TOKEN=self.issue())
        target = self.api(self.space, "alex")["clone_url"]
        git(self.checkout, "push", target, "candidate", env=credential, success=False)
        git(self.checkout, "push", target, "main:one", "main:two", env=credential, success=False)
        git(self.checkout, "push", target, "main:refs/tags/first", env=credential, success=False)
        store = self.root / "spaces" / (other + ".git")
        self.assertEqual(git(store, "branch", "--format=%(refname)"), "refs/heads/main")
        git(store, "cat-file", "-t", private_tip, success=False)
        self.assertEqual(self.api(self.space + "/status", "alex"), {"items": []})
        self.assertEqual(list((self.root / "staging").iterdir()), [])
