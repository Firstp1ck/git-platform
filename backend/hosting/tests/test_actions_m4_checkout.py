"""M4 checkout functional tests: a real Git client against the scoped smart-HTTP view.

Covers the checklist 25 cases the live M4 test leaves open: sparse checkout of the pinned
event commit, a branch that moves before checkout, an explicitly missing commit, and removal
of the temporary credential material the checkout flow uses. These tests make no claim about
how much history a sparse checkout transfers or about upstream `actions/checkout` versions.
"""

import base64
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import mock
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

from django.core.handlers.wsgi import WSGIHandler
from django.core.signals import request_finished, request_started
from django.db import close_old_connections
from django.test import override_settings

from hosting.actions import git_compat
from hosting.actions import grants as actions_grants
from hosting.actions import workers as actions_workers
from hosting.git import repository_path
from hosting.models import JobAttempt

from .base import git
from .test_actions_m1 import ActionsM1Case
from .test_reviews import key

GIT_DEADLINE_SECONDS = 30
SOCKET_TIMEOUT_SECONDS = 10

ENFORCEMENT = {
    "cgroup_v2": True,
    "swap_zero": True,
    "io_controller": True,
    "scratch_enforced": True,
    "effective_limits_verified": True,
    "gateway_only": True,
    "pids_max": 256,
    "memory_mib": 1024,
    "scratch_mib": 1024,
}

WORKFLOW = """name: M4 Checkout
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
WORKFLOW_PATH = ".github/workflows/m4-checkout.yml"


class _QuietHandler(WSGIRequestHandler):
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, *args):
        pass


class LoopbackGit:
    """The real Django application on 127.0.0.1, served from the test thread while Git runs.

    Requests are handled on the calling thread so they share the test's database connection and
    transaction. Each Git command runs with an isolated HOME and no system or global config, and
    its output goes to files so a full pipe cannot stall the serving loop.
    """

    def __init__(self, test, root, slug, token):
        self.test = test
        self.root = root
        self.token = token
        self.auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self.home = root / "client-home"
        self.home.mkdir(mode=0o700)
        self.httpd = WSGIServer(("127.0.0.1", 0), _QuietHandler)
        self.httpd.set_app(WSGIHandler())
        self.httpd.timeout = 0.05
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.url = f"{self.base}/_actions/git/{slug}.git"
        self.server_tempdirs = []
        # The test client detaches these too: closing "old" connections would end the test's
        # transaction, because autocommit is off inside it.
        request_started.disconnect(close_old_connections)
        request_finished.disconnect(close_old_connections)
        test.addCleanup(self.close)

    def close(self):
        request_started.connect(close_old_connections)
        request_finished.connect(close_old_connections)
        self.httpd.server_close()

    def redact(self, text):
        for secret in (self.token, self.auth):
            text = text.replace(secret, "[redacted]")
        return text

    def _recording_tempdir(self):
        real = tempfile.TemporaryDirectory

        def recording(*args, **kwargs):
            created = real(*args, **kwargs)
            self.server_tempdirs.append(Path(created.name))
            return created

        return recording

    def run(self, *args, cwd, auth=True):
        """Run one Git command against the loopback server and return (code, stdout, stderr)."""
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "LC_ALL": "C",
        }
        if auth:
            # Config from the environment keeps the header out of the process arguments.
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"http.{self.base}/_actions/git/.extraheader",
                GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {self.auth}",
            )
        out_path = self.root / f"git-out-{key()[:8]}"
        err_path = self.root / f"git-err-{key()[:8]}"
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=", *args],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
            deadline = time.monotonic() + GIT_DEADLINE_SECONDS
            with mock.patch.object(
                git_compat.tempfile, "TemporaryDirectory", self._recording_tempdir()
            ):
                while proc.poll() is None:
                    if time.monotonic() > deadline:
                        proc.kill()
                        proc.wait(timeout=5)
                        self.test.fail(f"git {args[0]} exceeded {GIT_DEADLINE_SECONDS}s")
                    self.httpd.handle_request()
        stdout = self.redact(out_path.read_text(errors="replace"))
        stderr = self.redact(err_path.read_text(errors="replace"))
        out_path.unlink()
        err_path.unlink()
        return proc.returncode, stdout, stderr

    def ok(self, *args, cwd, auth=True):
        code, stdout, stderr = self.run(*args, cwd=cwd, auth=auth)
        self.test.assertEqual(code, 0, f"git {args[0]} failed: {stderr}")
        return stdout.strip()


def _local(directory, *args):
    """Read-only inspection of a client workspace, never touching the network."""
    return git(directory, *args)


def _blob_oid(data):
    """The blob OID Git assigns to `data`, computed without any repository."""
    return (
        subprocess.run(
            ["git", "hash-object", "--stdin"],
            input=data,
            capture_output=True,
            check=True,
            timeout=10,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        )
        .stdout.decode()
        .strip()
    )


def _worktree_files(workspace):
    return {
        str(path.relative_to(workspace))
        for path in workspace.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(workspace).parts
    }


@override_settings(ACTIONS_ENABLED=True)
class ScopedCheckoutTests(ActionsM1Case):
    def setUp(self):
        super().setUp()
        self.pool = actions_workers.enroll_pool(
            name="linux-m4-checkout",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest="a" * 64,
            enabled=True,
            egress_policy="gateway_only",
            max_concurrent_jobs=2,
            job_timeout_seconds=120,
            run_timeout_seconds=300,
        )
        self.sup, _ = actions_workers.enroll_supervisor(
            self.pool, "sup-m4-checkout", machine_id="machine-m4-co"
        )
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gp-m4-co-")))
        self.slug = f"{self.repo_row.owner.username}/{self.repo_row.name}"

    def claim(self, commit):
        """Dispatch the checkout workflow at `commit`, claim it and return (job, contents token)."""
        approved = self.approve_req(WORKFLOW_PATH, ref=commit)
        self.assertEqual(approved.status_code, 200, approved.content)
        dispatched = self.owner.post(
            f"{self.actions_url}/{approved.json()['id']}/dispatch",
            json.dumps({"request_id": key(), "ref": commit, "inputs": {}}),
            content_type="application/json",
        )
        self.assertEqual(dispatched.status_code, 200, dispatched.content)
        claimed = actions_workers.poll_and_claim(
            self.sup,
            machine_id="machine-m4-co",
            scope_id=f"scope-{key()[:8]}",
            image_digest="a" * 64,
            protocol_version=1,
            enforcement=ENFORCEMENT,
        )
        self.assertIsNotNone(claimed["job"])
        attempt = JobAttempt.objects.select_related("job").get(claim_id=claimed["job"]["claim_id"])
        actions_workers.issue_permit(self.sup, attempt.claim_id, message_id=f"p-{key()[:8]}")
        issued = actions_grants.issue_claim_grants(
            attempt,
            scopes=actions_grants.compute_effective_permissions(workflow_spec={"contents": "read"}),
        )
        self.assertEqual(attempt.job.plan["source_commit"], commit)
        return attempt.job, issued["api_token"]

    def git_client(self, token):
        return LoopbackGit(self, self.scratch, self.slug, token)

    def workspace(self, remote, name):
        ws = self.scratch / name
        ws.mkdir()
        _local(ws, "init", "-q")
        _local(ws, "remote", "add", "origin", remote.url)
        return ws

    def advertised(self, remote):
        listing = remote.ok("ls-remote", remote.url, cwd=self.scratch)
        return {ref: oid for oid, _, ref in (line.partition("\t") for line in listing.splitlines())}

    def assert_server_tempdirs_removed(self, remote):
        self.assertTrue(remote.server_tempdirs, "the scoped view never built a temporary view")
        for path in remote.server_tempdirs:
            self.assertTrue(path.name.startswith("gp-act-"), path)
            self.assertFalse(path.exists(), f"scoped view left {path.name} behind")

    def test_sparse_checkout_materializes_only_selected_paths_of_the_pinned_commit(self):
        content = {
            "top.txt": b"top-level\n",
            "src/app.txt": b"selected app\n",
            "src/bin.dat": bytes(range(256)),
            "src/nested/deep.txt": b"selected deep\n",
            "docs/guide.txt": b"outside the selection\n",
            "tools/run.sh": b"#!/bin/sh\necho outside\n",
        }
        pinned = self.commit_files({WORKFLOW_PATH: WORKFLOW, **content}, "sparse fixture")
        # The expected tree comes from the owner's clone, never from the scoped view, and the
        # files this test wrote must carry the blobs Git computes from their bytes.
        expected_blobs = {}
        for line in git(self.work, "ls-tree", "-r", pinned).splitlines():
            meta, _, path = line.partition("\t")
            expected_blobs[path] = meta.split()[2]
        for path, data in content.items():
            self.assertEqual(expected_blobs[path], _blob_oid(data), path)
        self.assertEqual(expected_blobs[WORKFLOW_PATH], _blob_oid(WORKFLOW.encode()))
        selected = {path for path in expected_blobs if "/" not in path or path.startswith("src/")}
        self.assertTrue(
            set(expected_blobs) - selected, "the fixture has nothing outside the selection"
        )
        # A later commit on the same branch must not leak into the pinned checkout.
        later = self.commit_files({"src/app.txt": "changed after the event\n"}, "after event")
        _job, token = self.claim(pinned)

        remote = self.git_client(token)
        ws = self.workspace(remote, "sparse")
        _local(ws, "sparse-checkout", "set", "--cone", "src")
        remote.ok("fetch", "--no-tags", "--depth", "1", "origin", pinned, cwd=ws)
        _local(ws, "checkout", "-q", "--detach", "FETCH_HEAD")

        self.assertEqual(_local(ws, "rev-parse", "HEAD"), pinned)
        self.assertNotEqual(pinned, later)
        self.assertEqual(_local(ws, "rev-parse", "--is-shallow-repository"), "true")

        # Cone mode always keeps top-level files; everything outside `src/` stays absent.
        self.assertEqual(_worktree_files(ws), selected)
        for path in selected:
            self.assertEqual(_blob_oid((ws / path).read_bytes()), expected_blobs[path], path)
        for path in ("top.txt", "src/app.txt", "src/bin.dat", "src/nested/deep.txt"):
            self.assertEqual((ws / path).read_bytes(), content[path], path)

        # Every path of the commit is tracked with its independently computed blob; the
        # unselected ones are marked skip-worktree rather than missing from the fetch.
        staged = {}
        for line in _local(ws, "ls-files", "-s").splitlines():
            meta, _, path = line.partition("\t")
            staged[path] = meta.split()[1]
        self.assertEqual(staged, expected_blobs)
        tags = {
            path: tag
            for tag, path in (
                line.split(" ", 1) for line in _local(ws, "ls-files", "-v").splitlines()
            )
        }
        for path in expected_blobs:
            self.assertEqual(tags[path], "H" if path in selected else "S", path)

        # Guard against a vacuous pass: the hidden paths are real content of the pinned commit.
        _local(ws, "sparse-checkout", "disable")
        self.assertEqual(_worktree_files(ws), set(expected_blobs))
        for path in expected_blobs:
            self.assertEqual(_blob_oid((ws / path).read_bytes()), expected_blobs[path], path)
        for path, data in content.items():
            self.assertEqual((ws / path).read_bytes(), data, path)
        self.assert_server_tempdirs_removed(remote)

    def test_checkout_keeps_the_event_commit_after_its_branch_is_rewritten(self):
        base = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "-b", "topic")
        pinned = self.commit_files(
            {WORKFLOW_PATH: WORKFLOW, "event.txt": "pinned event content\n"},
            "event",
            branch="topic",
        )
        _job, token = self.claim(pinned)

        # Rewrite the branch so the event commit is no longer reachable from any branch.
        git(self.work, "checkout", "-q", "-B", "rewritten", base)
        moved = self.commit_files(
            {
                WORKFLOW_PATH: WORKFLOW,
                "event.txt": "moved tip content\n",
                "moved_only.txt": "tip\n",
            },
            "rewrite",
            branch="rewritten",
        )
        git(self.work, "push", "-q", "--force", "origin", "HEAD:refs/heads/topic")
        bare = repository_path(self.repo_row)
        self.assertEqual(git(bare, "rev-parse", "refs/heads/topic"), moved)
        self.assertEqual(
            git(bare, "merge-base", "--is-ancestor", pinned, "refs/heads/topic", success=False), ""
        )

        remote = self.git_client(token)
        refs = self.advertised(remote)
        self.assertEqual(refs["refs/heads/topic"], moved)
        self.assertEqual(refs[f"refs/actions/commit/{pinned}"], pinned)

        ws = self.workspace(remote, "moved")
        remote.ok("fetch", "--no-tags", "--depth", "1", "origin", pinned, cwd=ws)
        _local(ws, "checkout", "-q", "--detach", "FETCH_HEAD")
        self.assertEqual(_local(ws, "rev-parse", "HEAD"), pinned)
        self.assertEqual((ws / "event.txt").read_text(), "pinned event content\n")
        self.assertFalse((ws / "moved_only.txt").exists())

        # The moved branch was really visible to the same client, so Git chose the pinned commit.
        remote.ok("fetch", "--no-tags", "--depth", "1", "origin", "refs/heads/topic", cwd=ws)
        self.assertEqual(_local(ws, "rev-parse", "FETCH_HEAD"), moved)
        self.assertEqual(_local(ws, "rev-parse", "HEAD"), pinned)
        self.assertEqual(_local(ws, "show", "FETCH_HEAD:event.txt"), "moved tip content")
        self.assert_server_tempdirs_removed(remote)

    def test_a_missing_commit_fails_and_checks_out_nothing(self):
        pinned = self.commit_files({WORKFLOW_PATH: WORKFLOW, "real.txt": "real\n"}, "real")
        _job, token = self.claim(pinned)

        # A well-formed commit that exists only in an unrelated disposable repository.
        elsewhere = self.scratch / "elsewhere"
        elsewhere.mkdir()
        git(elsewhere, "init", "-q")
        (elsewhere / "real.txt").write_text("substitute content\n")
        git(elsewhere, "add", "-A")
        git(elsewhere, "commit", "-q", "-m", "never pushed")
        absent = git(elsewhere, "rev-parse", "HEAD")
        bare = repository_path(self.repo_row)
        git(bare, "cat-file", "-e", f"{absent}^{{commit}}", success=False)

        remote = self.git_client(token)
        refs = self.advertised(remote)
        self.assertEqual(refs[f"refs/actions/commit/{pinned}"], pinned)
        self.assertNotIn(absent, refs.values())

        def assert_fetch_refused(name):
            ws = self.workspace(remote, name)
            code, _stdout, stderr = remote.run(
                "fetch", "--no-tags", "--depth", "1", "origin", absent, cwd=ws
            )
            self.assertNotEqual(code, 0)
            # Current behavior: upload-pack refuses the want and exits non-zero, which the scoped
            # view reports as HTTP 503, so Git's own "not our ref" reason does not reach the client.
            self.assertIn("HTTP 503", stderr)
            self.assertNotIn("[redacted]", stderr)
            git(ws, "rev-parse", "--verify", "-q", "HEAD", success=False)
            git(ws, "cat-file", "-e", absent, success=False)
            # Git creates FETCH_HEAD before the transfer; a refused fetch must leave it empty.
            fetch_head = ws / ".git" / "FETCH_HEAD"
            self.assertEqual(fetch_head.read_text() if fetch_head.exists() else "", "")
            self.assertEqual(_worktree_files(ws), set())

        assert_fetch_refused("missing")
        # A second attempt, as a retrying checkout would make, gets the same refusal.
        assert_fetch_refused("missing-retry")

        # The same grant and client still fetch a commit that exists, so the refusals above are
        # specific to the absent object rather than a broken client, grant or server.
        ws = self.workspace(remote, "present")
        remote.ok("fetch", "--no-tags", "--depth", "1", "origin", pinned, cwd=ws)
        self.assertEqual(_local(ws, "rev-parse", "FETCH_HEAD"), pinned)
        self.assert_server_tempdirs_removed(remote)

    def test_persisted_checkout_credentials_are_removed_and_stop_working(self):
        pinned = self.commit_files({WORKFLOW_PATH: WORKFLOW, "real.txt": "real\n"}, "real")
        _job, token = self.claim(pinned)
        remote = self.git_client(token)
        ws = self.workspace(remote, "persist")
        remote.ok("fetch", "--no-tags", "--depth", "1", "origin", pinned, cwd=ws)
        _local(ws, "checkout", "-q", "--detach", "FETCH_HEAD")

        # Persist the header the way the reviewed checkout action does, then run its cleanup.
        header_key = f"http.{remote.base}/_actions/git/.extraheader"
        _local(ws, "config", header_key, f"AUTHORIZATION: basic {remote.auth}")
        config = ws / ".git" / "config"
        # Boolean checks with fixed messages so a failure never prints credential material.
        self.assertTrue(remote.auth in config.read_text(), "the header was never persisted")
        code, _stdout, _stderr = remote.run("ls-remote", "origin", cwd=ws, auth=False)
        self.assertEqual(code, 0, "the persisted header did not authenticate")

        _local(ws, "config", "--unset-all", header_key)
        for path in (ws / ".git").rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertFalse(token.encode() in data, f"{path.name} still holds the token")
                self.assertFalse(
                    remote.auth.encode() in data, f"{path.name} still holds the header"
                )
        self.assertFalse("extraheader" in config.read_text(), "the header entry survived cleanup")

        code, _stdout, stderr = remote.run(
            "fetch", "--no-tags", "--depth", "1", "origin", pinned, cwd=ws, auth=False
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("[redacted]", stderr)
        self.assert_server_tempdirs_removed(remote)
