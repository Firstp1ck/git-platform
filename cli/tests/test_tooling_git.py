"""Real Git smart HTTP on a disposable loopback host with a synthetic API."""

import base64
import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_gp import CLI, EXAMPLE, FIXTURES, TOKEN

BASIC = "Basic " + base64.b64encode(f"lab:{TOKEN}".encode()).decode()
COMMUNITY = json.loads((FIXTURES / "community.json").read_bytes())


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    remote = "/git/lab/relay.git"

    def reply(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def api(self, url):
        host = self.server
        if url.path == "/api/v1/account/identity":
            return dict(user="lab", scope="account", repo_id=None)
        if url.path in ("/api/v1/repos/7", "/api/v1/resolve/lab/old", "/api/v1/resolve/lab/relay"):
            return host.repo
        if url.path == "/api/v1/repos/7/pulls/42":
            return host.pull
        if url.path == "/api/v1/repos/7/branch":
            branch = parse_qs(url.query)["name"][0]
            result = subprocess.run(
                ["git", "rev-parse", "--verify", "refs/heads/" + branch],
                cwd=host.root / "relay.git",
                env=host.env,
                capture_output=True,
                timeout=5,
            )
            if branch == "main" and host.fail_main:
                return None
            if result.returncode:
                return dict(code="ref_not_found", detail="Missing.")
            return dict(name=branch, oid="1" * 40 if host.move else result.stdout.decode().strip())
        return None

    def do_GET(self):
        host = self.server
        url = urlsplit(self.path)
        auth = self.headers.get("Authorization")
        host.calls.append((self.command, url.path, auth))
        if url.path.startswith("/api/"):
            data = self.api(url)
            if data is None:
                return self.reply(503, b"{}")
            return self.reply(404 if "code" in data else 200, json.dumps(data).encode())
        if not url.path.startswith(self.remote + "/") or auth != host.expected:
            return self.reply(401, b"{}")
        if host.block:
            host.ready.set()
            host.resume.wait(6)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        result = subprocess.run(
            ["git", "http-backend"],
            env=dict(
                host.env,
                GIT_PROJECT_ROOT=str(host.root),
                GIT_HTTP_EXPORT_ALL="1",
                PATH_INFO="/relay.git" + url.path.removeprefix(self.remote),
                QUERY_STRING=url.query,
                REQUEST_METHOD=self.command,
                REMOTE_USER="lab",
                CONTENT_LENGTH=str(len(body)),
                CONTENT_TYPE=self.headers.get("Content-Type", ""),
            ),
            input=body,
            capture_output=True,
            check=True,
            timeout=10,
        )
        headers, payload = result.stdout.split(b"\r\n\r\n", 1)
        kind = next(
            line[14:] for line in headers.decode().splitlines() if line.startswith("Content-Type: ")
        )
        if host.lose and url.path.endswith("/git-receive-pack"):
            return
        if host.claim:
            host.claim.mkdir()
            host.claim = None
        if host.after_fetch and url.path.endswith("/git-upload-pack"):
            host.after_fetch()
        if host.after_discovery and url.path.endswith("/info/refs"):
            change, host.after_discovery = host.after_discovery, None
            change()
        self.reply(200, payload, kind)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class SmartHTTPCase(unittest.TestCase):
    def start(self, tls=False, handler=Handler):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(
            HOME=str(self.root), TMPDIR=str(self.root), PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1"
        )
        self.git(self.root, "init", "--bare", "-b", "main", "relay.git")
        host = self.host = HTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(host.server_close)
        self.origin = f"http://127.0.0.1:{host.server_port}"
        self.gp_env = dict(GIT_PLATFORM_URL=self.origin)
        if tls:
            self.origin = f"https://localhost:{host.server_port}"
            cert, key = self.root / "cert", self.root / "key"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-noenc",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost",
                    "-keyout",
                    key,
                    "-out",
                    cert,
                ],
                env=self.env,
                capture_output=True,
                check=True,
                timeout=10,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            host.socket = context.wrap_socket(host.socket, server_side=True)
            self.gp_env = dict(GIT_PLATFORM_HTTPS_ORIGIN=self.origin, SSL_CERT_FILE=str(cert))
        host.root, host.env, host.calls = self.root, self.env, []
        host.repo = dict(EXAMPLE["repo"], clone_url=self.origin + "/git/lab/relay.git")
        host.lose = host.move = host.fail_main = host.block = False
        host.expected, host.claim = BASIC, None
        host.pull, host.after_fetch, host.after_discovery = EXAMPLE["detail"], None, None
        worker = threading.Thread(target=host.serve_forever, args=(0.05,))
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(host.shutdown)

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Lab", "-c", "user.email=lab@example.invalid", *args],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            check=True,
            timeout=8,
        ).stdout.strip()

    def gp(self, *args, cwd=None, code=0, **env):
        self.host.calls.clear()
        result = subprocess.run(
            [sys.executable, "-B", CLI, "--json", *args],
            cwd=cwd or self.root,
            env={**self.env, **self.gp_env, "GIT_PLATFORM_TOKEN": TOKEN, **env},
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        for secret in (BASIC.split()[1], TOKEN):
            self.assertNotIn(secret, result.stderr + result.stdout)
        self.err = result.stderr
        if code:
            self.assertFalse(result.stdout)
            return json.loads(result.stderr.splitlines()[-1])
        return json.loads(result.stdout)

    def clone(self):
        source = self.root / 'checkout : α "here"'
        self.assertEqual(self.gp("repo", "clone", "7", source)["oid"], None)
        self.assertIn("git switch", self.err)
        self.assertEqual(self.git(source, "symbolic-ref", "HEAD"), "refs/heads/main")
        path = source / "notes α.txt"
        path.write_text("one\n")
        self.git(source, "add", path)
        self.git(source, "commit", "-m", "Initial")
        return source

    def push(self, source, branch="main", **kwargs):
        oid = self.git(source, "rev-parse", "HEAD")
        return self.gp("repo", "push", "7", "--branch", branch, "--oid", oid, cwd=source, **kwargs)


class SmartHTTPTests(SmartHTTPCase):
    def test_real_git_with_named_account_linked_checkout_and_alias(self):
        self.start()
        self.gp(
            "account",
            "add",
            "WORK",
            "--user",
            "lab",
            "--origin",
            self.origin,
            GIT_PLATFORM_TOKEN_WORK=TOKEN,
        )
        self.gp_env["GIT_PLATFORM_TOKEN_WORK"] = TOKEN
        self.assertTrue(self.gp("--account", "WORK", "doctor", "lab/old")["alias"])
        self.assertEqual(self.host.calls[-1], ("GET", "/git/lab/relay.git/info/refs", BASIC))
        source = self.clone()
        self.gp("account", "bind", "WORK", cwd=source)
        self.assertEqual(
            self.gp("auth", "status", cwd=source, GIT_DIR="/invalid")["source"], "binding"
        )
        self.assertIsNone(self.push(source)["new_pull"])
        self.assertTrue(self.gp("doctor", "7", cwd=source)["upload_pack"])
        linked = self.root / "linked"
        self.git(source, "worktree", "add", "-b", "fix/http", linked)
        self.assertEqual(self.gp("auth", "status", cwd=linked)["source"], "environment")
        self.gp("account", "bind", "WORK", cwd=linked)
        self.git(linked, "commit", "--allow-empty", "-m", "Next")
        head = self.git(linked, "rev-parse", "HEAD")
        alias = self.origin + "/git/lab/old.git"
        self.git(source, "config", "remote.origin.url", alias)
        self.git(source, "config", "url.file:///invalid.insteadOf", self.origin)
        sentinel = self.root / "unexpected"
        self.git(source, "config", "credential.helper", f"!touch {sentinel}")
        hook = source / ".git/hooks/pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {sentinel}\nexit 1\n")
        hook.chmod(0o700)
        refs = self.git(source, "show-ref")
        result = self.push(linked, "fix/http", GIT_DIR="/invalid", GIT_CONFIG_COUNT="99")
        self.assertEqual(result["new_pull"], self.origin + "/repos/7/pulls/new?ref=fix%2Fhttp")
        for part in ("lab/old", "lab/relay", "fix/http", head, "as lab"):
            self.assertIn(part, self.err)
        self.assertEqual(self.git(source, "show-ref"), refs)
        self.assertFalse(sentinel.exists())
        self.assertEqual(self.git(source, "config", "remote.origin.url"), alias)
        target = self.root / "review"
        self.assertIsNone(self.gp("pr", "checkout", "7", "42", target)["branch"])
        self.assertEqual(self.git(target, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(target, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.git(target, "fsck", "--strict")
        self.host.move = True
        failed = self.root / "moved"
        self.gp("pr", "checkout", "7", "42", failed, code=3)
        self.assertFalse(failed.exists())
        self.assertFalse(list(self.root.glob(".gp-*")))
        self.git(source, "config", "remote.origin.pushurl", alias)
        self.push(linked, "fix/http", code=2)
        self.assertFalse(self.host.calls)

    def test_private_ca_directory_for_api_and_git(self):
        self.start(tls=True)
        roots = self.root / "roots"
        roots.mkdir()
        Path(self.gp_env.pop("SSL_CERT_FILE")).rename(roots / "localhost.pem")
        subprocess.run(["openssl", "rehash", roots], timeout=5, check=True)
        self.gp_env["SSL_CERT_DIR"] = str(roots)
        self.assertTrue(self.gp("doctor", "7")["upload_pack"])
        self.push(self.clone())

    def proposal(self):
        self.start()
        source = self.clone()
        base = self.push(source)["oid"]
        (source / "notes α.txt").write_text("proposed\n")
        self.git(source, "commit", "-am", "Proposed change")
        oid = self.git(source, "rev-parse", "HEAD")
        fork = dict(COMMUNITY["reopened_fork"], head_oid=oid)
        self.host.pull = dict(COMMUNITY["pull"], fork=fork)
        bare = self.root / "relay.git"
        self.git(bare, "fetch", str(source), f"HEAD:{fork['ref']}")
        self.assertNotEqual(base, oid)
        self.host.calls.clear()
        return bare, fork

    def test_published_ref_survives_reopen_without_using_an_upstream_branch(self):
        _, fork = self.proposal()
        for guest in (False, True):
            dest = self.root / ("public" if guest else "member")
            flags = []
            if guest:
                flags = ["--anonymous"]
                self.host.repo.update(
                    visibility="public",
                    role="visitor",
                    can_push=False,
                    can_collaborate=False,
                    can_administer=False,
                )
                self.host.expected = None
            result = self.gp(
                *flags,
                "pr",
                "checkout",
                "lab/old",
                "42",
                dest,
                GIT_CONFIG_COUNT="99",
                GIT_DIR="/invalid",
            )
            self.assertEqual(
                result, dict(id=7, directory=str(dest), branch=None, oid=fork["head_oid"])
            )
            self.assertEqual(self.git(dest, "rev-parse", "HEAD"), fork["head_oid"])
            self.assertEqual(self.git(dest, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
            self.assertEqual((dest / "notes α.txt").read_text(), "proposed\n")
            self.assertEqual(
                self.git(dest, "remote", "get-url", "origin"), self.host.repo["clone_url"]
            )
            self.assertFalse(
                self.git(dest, "for-each-ref", "refs/heads", "refs/remotes", "refs/tags")
            )
            self.assertNotIn(TOKEN, (dest / ".git/config").read_text())
            self.assertNotIn(BASIC, (dest / ".git/config").read_text())
            self.git(dest, "fsck", "--strict")
            paths = [path for _, path, _ in self.host.calls]
            self.assertEqual(paths.count("/api/v1/repos/7/pulls/42"), 2)
            self.assertEqual(paths[-1], "/api/v1/repos/7")
            self.assertFalse(any("/branch" in path for path in paths))
            for _, path, auth in self.host.calls:
                if path.startswith("/git/"):
                    self.assertTrue(path.startswith("/git/lab/relay.git/"))
                    self.assertEqual(auth, self.host.expected)
                else:
                    self.assertEqual(auth, None if guest else "Bearer " + TOKEN)

    def test_proposal_refusal_leaves_no_checkout(self):
        bare, fork = self.proposal()
        target = self.root / "proposed"

        def refuse():
            self.gp("pr", "checkout", "7", "42", target, code=3)
            self.assertFalse(target.exists())
            self.assertFalse(list(self.root.glob(".gp-*")))
            self.assertFalse(any(path.endswith("/branch") for _, path, _ in self.host.calls))

        original = self.host.pull
        for bad in (
            None,
            dict(fork, ready=False),
            dict(fork, ref="refs/heads/main"),
            dict(fork, ref=fork["ref"] + "0"),
        ):
            self.host.pull = dict(original, fork=bad)
            if bad is None:
                del self.host.pull["fork"]
            refuse()
            self.assertFalse(any(path.startswith("/git/") for _, path, _ in self.host.calls))

        for changes in (
            dict(ready=False),
            dict(generation=3),
            dict(head_oid="1" * 40),
            dict(ref="refs/git-platform/proposals/42/2"),
        ):
            self.host.pull = original
            current = dict(original, fork=dict(fork, **changes))
            self.host.after_fetch = lambda row=current: setattr(self.host, "pull", row)
            refuse()
            self.assertIn("git-upload-pack", self.host.calls[-2][1])
        repo = self.host.repo
        self.host.pull = original
        self.host.after_fetch = lambda: setattr(
            self.host,
            "repo",
            dict(repo, name="changed", clone_url=self.origin + "/git/lab/changed.git"),
        )
        refuse()
        self.host.after_fetch, self.host.repo = None, repo
        self.host.after_discovery = lambda: self.git(bare, "update-ref", fork["ref"], "main")
        refuse()
        self.assertIn("fetched proposal", self.err)
        refuse()
        self.git(bare, "update-ref", "-d", fork["ref"])
        self.git(bare, "update-ref", "refs/heads/" + fork["ref"], fork["head_oid"])
        refuse()
        self.git(bare, "update-ref", fork["ref"], fork["head_oid"])
        self.host.after_discovery = lambda: self.git(bare, "update-ref", "-d", fork["ref"])
        refuse()

    def test_https_clone_push_and_anonymous_read(self):
        self.start(tls=True)
        self.assertTrue(self.gp("doctor", "7")["upload_pack"])
        source = self.clone()
        oid = self.push(source)["oid"]
        self.host.expected = None
        self.host.repo.update(
            visibility="public",
            role="visitor",
            can_administer=False,
            can_collaborate=False,
            can_push=False,
        )
        copy = self.root / "copy"
        self.assertEqual(self.gp("--anonymous", "repo", "clone", "7", copy)["oid"], oid)
        self.assertTrue(all(auth is None for _, _, auth in self.host.calls))
        self.assertEqual((copy / "notes α.txt").read_text(), "one\n")
        self.assertNotIn(TOKEN, (copy / ".git/config").read_text())

    def test_remote_failure_is_not_a_rejection(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_git import Failure, transmit

        oid = "f" * 40
        git = unittest.mock.Mock()
        prefix = f"!\t{oid}:refs/heads/main\t".encode()
        for summary, code in (
            (b"[rejected] (non-fast-forward)", "push_rejected"),
            (b"[remote rejected] (protected branch)", "push_rejected"),
            (b"[remote failure] (remote failed to report status)", "push_unverified"),
            (b"unknown", "push_unverified"),
        ):
            git.run.return_value = (1, prefix + summary + b"\n")
            with self.assertRaises(Failure) as caught:
                transmit(git, None, {"clone_url": "unused"}, "main", oid, None)
            self.assertEqual(caught.exception.code, code)

    def test_rejection_lost_result_and_failed_verification(self):
        self.start()
        source = self.clone()
        self.host.lose = True
        self.assertEqual(self.push(source, code=3)["code"], "push_unverified")
        self.assertFalse(any(path.endswith("/branch") for _, path, _ in self.host.calls))
        self.assertEqual(
            self.git(self.root / "relay.git", "rev-parse", "main"),
            self.git(source, "rev-parse", "HEAD"),
        )
        self.host.lose = False
        self.host.move = True
        error = self.push(source, code=3)
        self.assertEqual(error["code"], "push_unverified")
        self.assertIn("acknowledged", error["detail"])
        self.host.move = False
        self.host.fail_main = True
        linked = self.root / "topic"
        self.git(source, "worktree", "add", "-b", "topic", linked)
        self.assertIsNone(self.push(linked, "topic")["new_pull"])
        self.assertIn("Could not check main", self.err)
        self.host.fail_main = False
        other = self.root / "other"
        self.gp("repo", "clone", "7", other)
        self.git(other, "commit", "--allow-empty", "-m", "Advance")
        self.push(other)
        self.assertEqual(self.push(source, code=3)["code"], "push_rejected")

    def test_interrupt_before_process_handle_returns(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_git import Git

        popen = subprocess.Popen
        children = []

        def launch(command, **kwargs):
            child = popen(["/bin/sleep", "10"], **kwargs)
            children.append(child)
            signal.raise_signal(signal.SIGINT)
            return child

        with tempfile.TemporaryDirectory() as home, patch("subprocess.Popen", launch):
            try:
                with self.assertRaises(KeyboardInterrupt):
                    Git(home, time.monotonic() + 2).version()
                self.assertEqual(children[0].returncode, -signal.SIGKILL)
            finally:
                for child in children:
                    child.kill()
                    child.wait(timeout=2)

    def test_interrupt_wins_over_launch_error(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_git import Git

        def launch(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            raise FileNotFoundError

        with tempfile.TemporaryDirectory() as home, patch("subprocess.Popen", launch):
            with self.assertRaises(KeyboardInterrupt):
                Git(home, time.monotonic() + 2).version()

    def test_cleanup_follows_private_stage_after_rename(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_git import destination, stage

        with tempfile.TemporaryDirectory() as root:
            with destination(str(Path(root) / "copy")) as (parent, _):
                with stage(parent) as (_, cwd):
                    (Path(cwd) / "partial").touch()
                    original = next(Path(root).glob(".gp-*"))
                    moved = original.rename(Path(root) / "moved")
                    original.mkdir()
                    (original / "unrelated").touch()
                self.assertTrue((original / "unrelated").exists())
                self.assertEqual(list(moved.iterdir()), [])

    def test_cancel_in_flight_git_and_preserve_destination(self):
        self.start()
        self.host.block = True
        self.host.ready = threading.Event()
        self.host.resume = threading.Event()
        target = self.root / "cancelled"
        with subprocess.Popen(
            [sys.executable, "-B", CLI, "--json", "repo", "clone", "7", target],
            cwd=self.root,
            env={**self.env, **self.gp_env, "GIT_PLATFORM_TOKEN": TOKEN},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                self.assertTrue(self.host.ready.wait(5))
                process.send_signal(signal.SIGINT)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 130, stderr)
                self.assertFalse(stdout)
                self.assertNotIn(TOKEN.encode(), stderr)
                self.assertNotIn(BASIC.encode(), stderr)
                self.assertFalse(target.exists())
                self.assertFalse(list(self.root.glob(".gp-*")))
            finally:
                self.host.resume.set()
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)

    def test_only_local_url_and_confirmed_commit_can_be_sent(self):
        self.start()
        source = self.clone()
        self.gp("repo", "push", "7", "--branch", "main", "--oid", "0" * 40, cwd=source, code=2)
        self.assertFalse(self.host.calls)
        included = self.root / "included"
        included.write_text('[remote "origin"]\nurl = ' + self.host.repo["clone_url"] + "\n")
        self.git(source, "config", "include.path", included)
        self.git(source, "config", "--unset", "remote.origin.url")
        self.push(source, code=2)
        self.assertFalse(self.host.calls)
        for url in (
            "http://127.0.0.1:1/git/lab/relay.git",
            self.origin.replace("://", "://lab@") + "/git/lab/relay.git",
        ):
            self.git(source, "config", "remote.origin.url", url)
            self.push(source, code=2)
            self.assertFalse(self.host.calls)
        self.git(source, "config", "--add", "remote.origin.url", self.host.repo["clone_url"])
        self.push(source, code=2)
        self.assertFalse(self.host.calls)

    def test_origin_publication_and_advertisement_guards(self):
        self.start()
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_git import remote_name, valid_advertisement
            from gp_transfer import UsageError
        self.assertEqual(
            remote_name("http://127.0.0.1:80", "http://127.0.0.1/git/lab/relay.git"), "lab/relay"
        )
        for url in (
            "http://127.0.0.1/git/lab/relay.git",
            "http://127.0.0.1:1/git/lab/relay.git",
            self.origin + "/git/lab/relay.git?x",
            "file:///tmp/repo",
        ):
            with self.assertRaises(UsageError):
                remote_name(self.origin, url)
        for data in (
            b"",
            b"0000",
            b"001e# service=git-upload-pack\n0000",
            b"001e# service=git-upload-pack\n00000000noise",
        ):
            self.assertFalse(valid_advertisement(data))
        link = self.root / "alias"
        link.symlink_to(self.root)
        for path in (self.root, link, link / "copy"):
            self.gp("repo", "clone", "7", path, code=2)
            self.assertFalse(self.host.calls)
        target = self.host.claim = self.root / "claimed"
        self.gp("repo", "clone", "7", target, code=3)
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(list(self.root.glob(".gp-*")))
        self.host.repo["clone_url"] = "http://127.0.0.1:1/git/lab/relay.git"
        self.gp("doctor", "7", code=2)
        self.assertFalse(any(path.startswith("/git/") for _, path, _ in self.host.calls))
