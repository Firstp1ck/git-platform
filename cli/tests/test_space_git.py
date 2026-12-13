"""Real private smart HTTP transfers with separate synthetic API and Git credentials."""

import base64
import json
import subprocess

from test_gp import FIXTURES, TOKEN
from test_tooling_git import Handler, SmartHTTPCase

DETAIL = json.loads((FIXTURES / "spaces.json").read_bytes())["detail"]
SID = DETAIL["id"]
SPACE = ["7", SID]
PATH = f"/api/v1/repos/7/spaces/{SID}"
SECRET = "spc_" + "s" * 43
BASIC = "Basic " + base64.b64encode(f"ben:{SECRET}".encode()).decode()
BRANCH = ["--branch", "candidate"]


class SpaceHandler(Handler):
    remote = f"/git/spaces/7/{SID}.git"

    def api(self, url):
        host = self.server
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return None
        if url.path == "/api/v1/account/identity":
            return dict(user=host.user, scope="account", repo_id=None)
        if url.path == PATH:
            return host.space
        if url.path == PATH + "/branches":
            result = subprocess.run(
                ["git", "for-each-ref", "--format=%(refname:strip=2) %(objectname)", "refs/heads/"],
                cwd=host.root / "relay.git",
                env=host.env,
                capture_output=True,
                check=True,
                text=True,
                timeout=5,
            )
            return dict(
                items=[
                    dict(name=name, oid="1" * 40 if host.move else oid)
                    for name, oid in (line.split() for line in result.stdout.splitlines())
                ]
            )
        return None


class SpaceGitTests(SmartHTTPCase):
    def setUp(self):
        self.start(handler=SpaceHandler)
        self.host.expected = BASIC
        self.host.user = "ben"
        self.url = self.origin + SpaceHandler.remote
        self.host.space = dict(DETAIL, clone_url=self.url, role="contributor", rules=[])
        self.gp_env["GIT_PLATFORM_SPACE_TOKEN"] = SECRET
        self.checkout = self.root / "private : α"
        self.remote = self.root / "relay.git"

    def private(self, action, *args, **kwargs):
        result = self.gp(
            "space",
            action,
            *SPACE,
            *args,
            cwd=self.root if action == "clone" else self.checkout,
            **kwargs,
        )
        for secret in (SECRET, BASIC.split()[1]):
            self.assertNotIn(secret, self.err + json.dumps(result))
        for _, path, auth in self.host.calls:
            self.assertEqual(auth, BASIC if path.startswith("/git/") else "Bearer " + TOKEN)
        return result

    def initial(self):
        result = self.private("clone", self.checkout)
        self.assertIsNone(result["oid"])
        self.assertEqual(self.git(self.checkout, "remote", "get-url", "origin"), self.url)
        self.assertEqual(self.git(self.checkout, "config", "credential.useHttpPath"), "true")
        config = (self.checkout / ".git/config").read_text()
        for secret in (TOKEN, SECRET, BASIC):
            self.assertNotIn(secret, config)
        self.assertFalse((self.checkout / ".git/objects/info/alternates").exists())
        (self.checkout / "README.md").write_text("Baseline\nUnchanged line\n")
        self.git(self.checkout, "add", ".")
        self.git(self.checkout, "commit", "-m", "Initial")
        return self.git(self.checkout, "rev-parse", "HEAD")

    def test_bound_account_private_checkout_mixed_edit_and_verified_push(self):
        oid = self.initial()
        self.gp_env["GIT_PLATFORM_TOKEN_WORK"] = TOKEN
        self.gp("account", "add", "WORK", "--user", "ben", "--origin", self.origin)
        self.gp("account", "bind", "WORK", cwd=self.checkout)
        self.gp_env["GIT_PLATFORM_TOKEN"] = "wrong"
        self.assertEqual(self.private("push", "--branch", "main")["oid"], oid)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), oid)
        self.git(self.checkout, "switch", "-c", "candidate")
        new = self.private("preview", *BRANCH)
        self.assertIsNone(new["remote_oid"])
        self.assertFalse(new["changes"][0]["selected"])
        self.assertEqual(self.private("push", *BRANCH)["oid"], oid)
        self.host.space["rules"] = [dict(DETAIL["rules"][0], paths=["README.md", "docs/"])]
        marker = self.root / "hook"
        hook = self.checkout / ".git/hooks/pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        hook.chmod(0o700)
        (self.checkout / "draft").write_text("Removed inside this push")
        self.git(self.checkout, "add", ".")
        self.git(self.checkout, "commit", "-m", "Private intermediate")
        self.git(self.checkout, "rm", "draft")
        full = "Public edit\nUnchanged line\n"
        (self.checkout / "README.md").write_text(full)
        (self.checkout / "docs").mkdir()
        (self.checkout / "docs/new").write_text("Addition")
        (self.checkout / "docs-private").write_text("Private budget")
        self.git(self.checkout, "add", ".")
        self.git(self.checkout, "commit", "-m", "Private reason")
        proposed = self.git(self.checkout, "rev-parse", "HEAD")
        (self.checkout / "README.md").write_text("Uncommitted")
        preview = self.private("preview", *BRANCH, GIT_PLATFORM_SPACE_TOKEN="")
        self.assertEqual((preview["remote_oid"], preview["oid"]), (oid, proposed))
        self.assertEqual(preview["members"], DETAIL["members"])
        self.assertIn("Selected additions are disabled.", preview["conflicts"])
        self.assertEqual(
            {r["path"]: r.get("text") for r in preview["changes"]},
            {"README.md": full, "docs/new": "Addition", "docs-private": None},
        )
        self.assertNotIn("Private budget", json.dumps(preview))
        self.assertEqual(self.git(self.remote, "rev-parse", "candidate"), oid)
        self.assertEqual(self.private("push", *BRANCH)["oid"], proposed)
        self.assertFalse(marker.exists())
        self.assertEqual(self.git(self.remote, "show", "candidate:docs-private"), "Private budget")
        self.assertEqual(self.private("preview", *BRANCH)["changes"], [])
        self.host.user = "alice"
        self.assertEqual(self.private("push", *BRANCH, code=2)["code"], "account_mismatch")
        self.assertEqual(len(self.host.calls), 1)
        self.host.user = "ben"
        self.gp_env["GIT_PLATFORM_TOKEN"] = TOKEN
        second = self.root / "second"
        self.assertEqual(self.private("clone", second)["oid"], oid)
        self.assertIn("Baseline", (second / "README.md").read_text())

    def test_wrong_origin_branch_and_push_override_stop_before_git_http(self):
        self.initial()
        self.private("push", *BRANCH, code=2)
        self.assertFalse(any(p.startswith("/git/") for _, p, _ in self.host.calls))
        for key, value in (
            ("remote.origin.url", self.origin + "/git/lab/relay.git"),
            ("remote.origin.url", self.url + "/"),
            ("remote.origin.url", self.url.replace(SID, "b" * 32)),
            ("remote.origin.pushurl", self.url),
            ("url.https://elsewhere.invalid/.insteadOf", self.origin),
        ):
            with self.subTest(key=key, value=value):
                self.git(self.checkout, "config", key, value)
                self.private("push", "--branch", "main", code=2)
                self.assertFalse(any(p.startswith("/git/") for _, p, _ in self.host.calls))
                self.git(self.checkout, "config", "--unset", key)
                self.git(self.checkout, "config", "remote.origin.url", self.url)
        self.host.space["clone_url"] = self.url + "?input=private"
        self.private("clone", self.root / "bad", code=3)
        self.assertNotIn("input", self.err)
        self.assertFalse((self.root / "bad").exists())

    def test_preview_accounts_for_net_removals_and_withholds_credentials(self):
        self.initial()
        self.git(self.checkout, "switch", "-c", "candidate")
        (self.checkout / "private").write_text("Budget")
        self.git(self.checkout, "add", ".")
        self.git(self.checkout, "commit", "-m", "Add a private file")
        self.private("push", *BRANCH)
        self.host.space["rules"] = DETAIL["rules"]
        self.git(self.checkout, "rm", "private")
        path = self.checkout / "README.md"
        path.write_text("Change\n")
        self.git(self.checkout, "commit", "-am", "Change and remove")
        preview = self.private("preview", *BRANCH)
        self.assertIn(
            "Removal and edit across the selection may hold publication.", preview["conflicts"]
        )
        path.write_text(SECRET)
        self.git(self.checkout, "commit", "-am", "Synthetic marker")
        self.assertEqual(self.private("preview", *BRANCH, code=3)["code"], "private_content")
        path.write_bytes(b"\0")
        self.git(self.checkout, "commit", "-am", "Binary")
        self.private("preview", *BRANCH, code=2)
        self.host.space["role"] = "viewer"
        self.private("push", *BRANCH, code=1)
        self.assertFalse(any(p.startswith("/git/") for _, p, _ in self.host.calls))

    def test_no_fallback_on_auth_failure_and_uncertain_acknowledgements(self):
        for token in ("", TOKEN):
            self.private("clone", self.checkout, code=2, GIT_PLATFORM_SPACE_TOKEN=token)
            self.assertIn(self.origin + "/repos/7/spaces/" + SID, self.err)
            self.assertFalse(self.checkout.exists())
        self.host.expected = "denied"
        self.private("clone", self.checkout, code=3)
        self.assertFalse(self.checkout.exists())
        self.host.expected = BASIC
        oid = self.initial()
        self.host.lose = True
        self.assertEqual(
            self.private("push", "--branch", "main", code=3)["code"], "push_unverified"
        )
        self.assertIn("space status", self.err)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), oid)
        self.host.lose, self.host.move = False, True
        self.assertEqual(
            self.private("push", "--branch", "main", code=3)["code"], "push_unverified"
        )
        self.private("preview", "--branch", "main", code=2)
