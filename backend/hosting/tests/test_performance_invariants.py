import gzip
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import connection
from django.test import Client, SimpleTestCase

from hosting import browse, languages
from hosting import git as git_mod
from hosting.api import read_snapshot
from hosting.models import PendingReceive, Repository

from .base import BackendCase, git


class SafeBranchAndHttpGzipTests(BackendCase):
    def test_safe_branch_fast_path_matches_git_check_ref_format(self):
        cases = [
            ("main", True),
            ("feat/perf-1_2", True),
            ("release/v1.2.3", True),
            ("a+b", True),
            ("", False),
            ("a..b", False),
            ("a//b", False),
            ("/leading", False),
            ("trailing/", False),
            (".hidden", False),
            ("dir/.hidden", False),
            ("branch.lock", False),
            ("branch.lock/sub", False),
            ("bad@{0}", False),
            ("bad name", False),
            ("trailing.", False),
            ("a" * 256, False),
        ]
        for name, expected_fast in cases:
            self.assertEqual(browse.is_safe_branch(name), expected_fast, name)
            if expected_fast:
                self.assertIsNotNone(
                    git_mod.git("check-ref-format", f"refs/heads/{name}", missing_ok=True),
                    f"Fast-path accepted branch rejected by git: {name}",
                )

    def test_static_js_css_gzip_preserves_no_store_and_never_compresses_api(self):
        dist = self.root / "dist"
        (dist / "assets").mkdir(parents=True)
        payload = b"export const value = 'git-platform-asset-payload';\n" * 60
        (dist / "assets" / "app.js").write_bytes(payload)

        # Gzipped GET for JS asset
        resp = self.client.get("/assets/app.js", HTTP_ACCEPT_ENCODING="gzip, deflate")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Encoding"], "gzip")
        self.assertIn("Accept-Encoding", resp["Vary"])
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertEqual(gzip.decompress(resp.content), payload)

        # Gzipped HEAD returns empty body with same Content-Encoding
        head = self.client.head("/assets/app.js", HTTP_ACCEPT_ENCODING="gzip")
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head["Content-Encoding"], "gzip")
        self.assertEqual(head.content, b"")

        # q=0 refuses gzip
        no_gz = self.client.get("/assets/app.js", HTTP_ACCEPT_ENCODING="gzip;q=0")
        self.assertEqual(no_gz.status_code, 200)
        self.assertNotIn("Content-Encoding", no_gz)
        self.assertIn("Accept-Encoding", no_gz["Vary"])
        self.assertEqual(b"".join(no_gz.streaming_content), payload)

        # Dynamic API responses must never be gzipped (BREACH / CLI contract)
        api_resp = self.owner.get("/api/v1/repos", HTTP_ACCEPT_ENCODING="gzip")
        self.assertEqual(api_resp.status_code, 200)
        self.assertNotIn("Content-Encoding", api_resp)

    def test_languages_scan_handles_case_dotfiles_and_modes(self):
        work = self.root / "work"
        work.mkdir()
        git(work, "init", "--initial-branch=main")
        (work / "README.md").write_text("hi\n")
        (work / "app.PY").write_text("x = 1\n")
        (work / "mod.ts").write_text("export const a = 1;\n")
        (work / ".py").write_text("ignored dotfile\n")
        (work / "sub").mkdir()
        (work / "sub" / ".rs").write_text("ignored nested dotfile\n")
        (work / "sub" / "run.sh").write_text("#!/bin/sh\n")
        (work / "sub" / "run.sh").chmod(0o755)
        git(work, "add", ".")
        git(work, "commit", "-m", "init")
        git(work, "push", str(self.bare), "main")
        repo = Repository.objects.get(pk=self.repo["id"])
        tip = languages.branch(repo)
        counts = languages.scan(repo, tip)
        self.assertEqual(dict(counts), {"python": 1, "typescript": 1, "shell": 1})

    def test_library_unknown_count_and_pending_receive_invariants(self):
        repo = Repository.objects.get(pk=self.repo["id"])
        # Fresh repo has known empty estimate; PendingReceive must mark it unknown.
        PendingReceive.objects.create(repo=repo, baseline=None)
        res = self.owner.get("/api/v1/library").json()
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["unknown"], 1)
        self.assertIsNone(res["items"][0]["languages"])
        # Filtering by min_stars=0 and sort=stars still returns the 0-star repo cleanly.
        res2 = self.owner.get("/api/v1/library?min_stars=0&sort=stars").json()
        self.assertEqual(res2["total"], 1)
        self.assertEqual(res2["items"][0]["stars"], 0)
        # Filtering by a language excludes the unknown repo while reporting unknown=1.
        res3 = self.owner.get("/api/v1/library?language=python").json()
        self.assertEqual(res3["total"], 0)
        self.assertEqual(res3["unknown"], 1)


class ReadSnapshotTransactionModeTests(SimpleTestCase):
    databases = {"default"}

    def test_first_request_on_worker_is_anonymous(self):
        def visit():
            try:
                self.assertIsNone(connection.connection)
                response = Client(HTTP_HOST="127.0.0.1:8000").get("/api/v1/explore")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(connection.transaction_mode, "IMMEDIATE")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(visit).result(timeout=8)

    def test_read_snapshot_uses_deferred_and_restores_immediate_on_error(self):
        observed = []
        original_start = connection._start_transaction_under_autocommit

        def spy():
            observed.append(connection.transaction_mode)
            return original_start()

        self.assertFalse(connection.in_atomic_block)
        self.assertEqual(connection.transaction_mode, "IMMEDIATE")
        with patch.object(connection, "_start_transaction_under_autocommit", side_effect=spy):
            with read_snapshot():
                with connection.cursor() as cur:
                    cur.execute("SELECT 1")
            with self.assertRaises(RuntimeError):
                with read_snapshot():
                    raise RuntimeError("boom")
        self.assertEqual(observed, ["DEFERRED", "DEFERRED"])
        self.assertEqual(connection.transaction_mode, "IMMEDIATE")
