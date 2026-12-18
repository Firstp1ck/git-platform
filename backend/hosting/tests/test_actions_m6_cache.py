"""M6 item 35: cache service v2, its scopes, budgets and cleanup."""

import hashlib
import itertools
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from hosting.actions import artifact_rpc, cache_rpc, cache_store, workers
from hosting.models import ActionCompatFailure, CacheEntry

from . import test_actions_m5 as m5
from .test_actions_m6_artifact_rpc import WORKFLOW, Running
from .test_landing import LandingCase

SERVICE = "/twirp/github.actions.results.api.v1.CacheService/"
VERSION = hashlib.sha256(b"paths|zstd").hexdigest()
OTHER_VERSION = hashlib.sha256(b"paths|gzip").hexdigest()
ARCHIVE = b"\x28\xb5\x2f\xfd" + bytes(range(256)) * 3


def plan(event, event_ref="", merge_ref=""):
    return {"event_name": event, "event_ref": event_ref, "merge_ref": merge_ref}


class ScopeTests(SimpleTestCase):
    """Which scopes a job reads, in order, and which one it may write."""

    def scopes(self, job_plan, default="refs/heads/main"):
        with patch.object(cache_rpc.sources, "default_branch_info", return_value=(default, "")):
            return cache_rpc.scopes(SimpleNamespace(plan=job_plan, repo=None))

    def test_scopes_follow_the_event(self):
        self.assertEqual(self.scopes(plan("push", "refs/heads/feature")), (["refs/heads/feature", "refs/heads/main"], "refs/heads/feature"))
        self.assertEqual(self.scopes(plan("push", "refs/heads/main")), (["refs/heads/main"], "refs/heads/main"))
        self.assertEqual(self.scopes(plan("release", "refs/tags/v1")), (["refs/tags/v1", "refs/heads/main"], "refs/tags/v1"))
        # A pull request writes its merge scope and reads its base branch before the default branch.
        self.assertEqual(
            self.scopes(plan("pull_request", "refs/heads/develop", "refs/pull/7/merge")),
            (["refs/pull/7/merge", "refs/heads/develop", "refs/heads/main"], "refs/pull/7/merge"),
        )
        # Events that act on untrusted input read their ref but write nothing.
        for event in ("issue_comment", "pull_request_review", "workflow_run", "pull_request_target", "discussion"):
            self.assertEqual(self.scopes(plan(event, "refs/heads/main")), (["refs/heads/main"], None), event)
        # A run without a branch or tag reads the default branch and writes nothing.
        self.assertEqual(self.scopes(plan("workflow_dispatch")), (["refs/heads/main"], None))
        self.assertEqual(self.scopes({}), (["refs/heads/main"], None))
        # A malformed merge ref is not a scope, nor is an over-long ref; an unborn default is skipped.
        self.assertEqual(
            self.scopes(plan("pull_request", "refs/heads/develop", "refs/pull/x/merge")),
            (["refs/heads/develop", "refs/heads/main"], None),
        )
        self.assertEqual(self.scopes(plan("push", "refs/heads/" + "b" * 250)), (["refs/heads/main"], None))
        self.assertEqual(self.scopes(plan("push", "refs/heads/feature"), default=""), (["refs/heads/feature"], "refs/heads/feature"))


class CacheHelpers:
    def rpc(self, token, method, body):
        return self.client.post(
            SERVICE + method, data=json.dumps(body), content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def ok(self, token, method, body):
        resp = self.rpc(token, method, body)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def transfer(self, method, url, data=b"", **headers):
        parts = urlsplit(url)
        call = getattr(self.client, method)
        if method == "put":
            return call(f"{parts.path}?{parts.query}", data=data, content_type="application/octet-stream", **headers)
        return call(f"{parts.path}?{parts.query}", **headers)

    def content(self, response):
        try:
            return b"".join(response.streaming_content) if response.streaming else response.content
        finally:
            response.close()

    def as_event(self, job_plan):
        """Let every job of the test run as `job_plan`'s event (job plans are immutable)."""
        real = cache_rpc.scopes
        self.enterContext(
            patch.object(cache_rpc, "scopes", side_effect=lambda job: real(SimpleNamespace(plan=job_plan, repo=job.repo)))
        )

    def save(self, running, key, body=ARCHIVE, version=VERSION):
        created = self.ok(running.runtime_token, "CreateCacheEntry", {"key": key, "version": version})
        self.assertTrue(created["ok"], created)
        self.assertEqual(self.transfer("put", created["signed_upload_url"], body).status_code, 201)
        finalized = self.ok(
            running.runtime_token, "FinalizeCacheEntryUpload", {"key": key, "version": version, "size_bytes": str(len(body))}
        )
        self.assertTrue(finalized["ok"], finalized)
        return CacheEntry.objects.get(pk=int(finalized["entry_id"]))

    def restore(self, running, key, restore_keys=(), version=VERSION):
        return self.ok(
            running.runtime_token,
            "GetCacheEntryDownloadURL",
            {"key": key, "restore_keys": list(restore_keys), "version": version},
        )


class CacheCase(CacheHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.attempt, self.token = self.start(WORKFLOW)
        self.scope_ids = (f"m6-cache-{n}" for n in itertools.count())
        first, second = Running(self, next(self.scope_ids)), Running(self, next(self.scope_ids))
        self.a, self.b = sorted((first, second), key=lambda r: r.job.pk)
        self.default_ref = cache_rpc.sources.default_branch_info(self.a.job.repo)[0]
        self.assertTrue(self.default_ref.startswith("refs/heads/"))


class CacheRpcTests(CacheCase):
    def test_a_saved_cache_restores_by_exact_key_and_by_prefix(self):
        self.as_event(plan("push", self.default_ref))
        entry = self.save(self.a, "Linux-node-abc")
        self.assertEqual(
            (entry.scope, entry.state, entry.size, entry.sha256),
            (self.default_ref, "finalized", len(ARCHIVE), hashlib.sha256(ARCHIVE).hexdigest()),
        )
        path = cache_store._entry_path(entry)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o400)

        hit = self.restore(self.b, "Linux-node-abc", ["Linux-node-"])
        self.assertEqual((hit["ok"], hit["matched_key"]), (True, "Linux-node-abc"))
        download = self.transfer("get", hit["signed_download_url"])
        self.assertEqual((download.status_code, self.content(download)), (200, ARCHIVE))
        self.assertEqual(download["ETag"], f'"{entry.sha256}"')
        head = self.transfer("head", hit["signed_download_url"])
        self.assertEqual((head.status_code, head["Content-Length"], self.content(head)), (200, str(len(ARCHIVE)), b""))
        part = self.transfer("get", hit["signed_download_url"], HTTP_RANGE="bytes=4-9")
        self.assertEqual((part.status_code, self.content(part), part["Content-Range"]), (206, ARCHIVE[4:10], f"bytes 4-9/{len(ARCHIVE)}"))

        # The key as a prefix, then each restore key as a prefix; comparisons are case-sensitive.
        self.assertEqual(self.restore(self.b, "Linux-node")["matched_key"], "Linux-node-abc")
        self.assertEqual(self.restore(self.b, "Linux-node-xyz", ["nope-", "Linux-"])["matched_key"], "Linux-node-abc")
        self.assertFalse(self.restore(self.b, "linux-node-abc", ["linux-"])["ok"])
        # A different version (other paths or compression) misses.
        miss = self.restore(self.b, "Linux-node-abc", version=OTHER_VERSION)
        self.assertEqual(miss, {"ok": False, "signed_download_url": "", "matched_key": ""})

    def test_the_newest_prefix_match_wins_and_the_exact_key_beats_it(self):
        self.as_event(plan("push", self.default_ref))
        self.save(self.a, "deps-1")
        newer = self.save(self.b, "deps-2")
        self.assertEqual(self.restore(self.a, "deps-9", ["deps-"])["matched_key"], newer.key)
        self.assertEqual(self.restore(self.a, "deps-1", ["deps-"])["matched_key"], "deps-1")

    def test_lookups_search_the_own_scope_then_the_base_then_the_default_branch(self):
        base, feature = "refs/heads/develop", "refs/heads/feature"
        entries = {}
        for scope in (self.default_ref, base, feature, "refs/pull/3/merge"):
            # Saves are seeded through the store: a running job writes only its own scope.
            entry = cache_store.create(self.a.job, scope, "k-" + scope.rsplit("/", 1)[-1], VERSION)
            cache_store.upload(entry, _Stream(ARCHIVE), len(ARCHIVE))
            entries[scope] = cache_store.finalize(entry, len(ARCHIVE))
        with patch.object(cache_rpc.sources, "default_branch_info", return_value=(self.default_ref, "")):
            pull = plan("pull_request", base, "refs/pull/3/merge")
            real = cache_rpc.scopes
            with patch.object(cache_rpc, "scopes", side_effect=lambda job: real(SimpleNamespace(plan=pull, repo=job.repo))):
                self.assertEqual(self.restore(self.b, "x", ["k-"])["matched_key"], "k-merge")
                self.assertEqual(self.restore(self.b, "x", ["k-develop"])["matched_key"], "k-develop")
                self.assertEqual(self.restore(self.b, "x", ["k-" + self.default_ref.rsplit("/", 1)[-1]])["ok"], True)
                # Another branch's entries are not visible to the pull request.
                self.assertFalse(self.restore(self.b, "k-feature")["ok"])
            push = plan("push", feature)
            with patch.object(cache_rpc, "scopes", side_effect=lambda job: real(SimpleNamespace(plan=push, repo=job.repo))):
                self.assertEqual(self.restore(self.b, "x", ["k-"])["matched_key"], "k-feature")
                # A branch never reads a pull request's merge scope or a sibling branch.
                self.assertFalse(self.restore(self.b, "k-merge")["ok"])
                self.assertFalse(self.restore(self.b, "k-develop")["ok"])

    def test_untrusted_events_and_dispatches_read_but_do_not_write(self):
        # This dispatch run has no recorded ref: it reads the default branch and cannot save.
        refused = self.ok(self.a.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})
        self.assertEqual((refused["ok"], refused["signed_upload_url"]), (False, ""))
        # The prefix the cache action matches to report a policy denial, not a busy key.
        self.assertTrue(refused["message"].startswith("cache write denied: "), refused["message"])
        seeded = cache_store.create(self.a.job, self.default_ref, "k", VERSION)
        cache_store.upload(seeded, _Stream(ARCHIVE), len(ARCHIVE))
        cache_store.finalize(seeded, len(ARCHIVE))
        self.assertEqual(self.restore(self.b, "k")["matched_key"], "k")
        self.as_event(plan("issue_comment", self.default_ref))
        self.assertFalse(self.ok(self.b.runtime_token, "CreateCacheEntry", {"key": "other", "version": VERSION})["ok"])
        self.assertEqual(CacheEntry.objects.count(), 1)

    def test_the_first_writer_of_a_key_and_version_wins(self):
        self.as_event(plan("push", self.default_ref))
        first = self.ok(self.a.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})
        self.assertTrue(first["ok"])
        second = self.ok(self.b.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})
        self.assertEqual(second["ok"], False)
        self.assertIn("Another job", second["message"])
        # Another version of the key is a separate entry.
        self.assertTrue(self.ok(self.b.runtime_token, "CreateCacheEntry", {"key": "k", "version": OTHER_VERSION})["ok"])
        # The second job cannot finalize the first job's upload.
        self.assertEqual(self.transfer("put", first["signed_upload_url"], ARCHIVE).status_code, 201)
        stolen = self.ok(self.b.runtime_token, "FinalizeCacheEntryUpload", {"key": "k", "version": VERSION, "size_bytes": str(len(ARCHIVE))})
        self.assertFalse(stolen["ok"])
        # The database enforces the rule for writers that bypass the store.
        entry = CacheEntry.objects.get(key="k", version=VERSION)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CacheEntry.objects.create(
                repo_id=entry.repo_id, job_id=self.b.job.pk, scope=entry.scope, key="k", version=VERSION,
                token="b" * 32, created_at=timezone.now(), expires_at=timezone.now() + timedelta(hours=1),
            )
        # Once the first upload is abandoned, the key is free again.
        self.assertTrue(cache_store.abandon(entry))
        self.assertTrue(self.ok(self.b.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})["ok"])

    def test_uploads_are_one_put_blob_within_the_entry_limit(self):
        self.as_event(plan("push", self.default_ref))
        created = self.ok(self.a.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})
        url = created["signed_upload_url"]
        self.assertEqual(self.transfer("put", url + "&comp=block&blockid=AAAA", b"x").status_code, 400)
        self.assertEqual(self.transfer("post", url).status_code, 405)
        with override_settings(ACTIONS_CACHE_BYTES=len(ARCHIVE) - 1):
            too_big = self.transfer("put", url, ARCHIVE)
        self.assertEqual((too_big.status_code, too_big["x-ms-error-code"]), (413, "RequestBodyTooLarge"))
        # A download URL cannot upload, a tampered or expired signature is refused, and an
        # artifact signature does not open the cache route.
        self.assertEqual(self.transfer("put", url.replace("sp=w", "sp=r"), ARCHIVE).status_code, 403)
        self.assertEqual(self.transfer("put", url[:-1] + ("0" if url[-1] != "0" else "1"), ARCHIVE).status_code, 403)
        entry = CacheEntry.objects.get(key="k")
        server = SimpleNamespace(build_absolute_uri=lambda path: "http://testserver" + path)
        artifact_signed = artifact_rpc.signed_url(server, entry.token, "w", entry.expires_at)
        self.assertEqual(self.transfer("put", artifact_signed.replace("/blob/", "/cache/"), ARCHIVE).status_code, 403)
        expired = artifact_rpc.signed_url(
            server, entry.token, "w", timezone.now() - timedelta(seconds=1), route="cache", salt=cache_rpc._SIGNING_SALT
        )
        self.assertEqual(self.transfer("put", expired, ARCHIVE).status_code, 403)

        # Nothing uploaded yet, then a size that does not match the upload.
        def finalize(size):
            return self.rpc(self.a.runtime_token, "FinalizeCacheEntryUpload", {"key": "k", "version": VERSION, "size_bytes": size})

        self.assertEqual(finalize(str(len(ARCHIVE))).json()["code"], "invalid_argument")
        self.assertEqual(self.transfer("put", url, b"first").status_code, 201)
        # A retried upload replaces the earlier bytes.
        self.assertEqual(self.transfer("put", url, ARCHIVE).status_code, 201)
        self.assertEqual(finalize("5").json()["code"], "invalid_argument")
        self.assertEqual(finalize(len(ARCHIVE)).json()["ok"], True)
        # The entry is sealed: no further upload or finalize.
        late = self.transfer("put", url, b"late")
        self.assertEqual((late.status_code, late["x-ms-error-code"]), (409, "cache_upload_closed"))
        self.assertFalse(finalize(len(ARCHIVE)).json()["ok"])
        self.assertEqual(self.content(self.transfer("get", self.restore(self.a, "k")["signed_download_url"])), ARCHIVE)
        # The upload left no temporary file behind.
        self.assertEqual(os.listdir(cache_store._private_dir(str(entry.repo_id), "incoming")), [])

    def test_keys_and_versions_are_validated(self):
        def lookup(body):
            return self.rpc(self.a.runtime_token, "GetCacheEntryDownloadURL", {"version": VERSION, **body}).json()

        self.assertEqual(lookup({"key": "a,b"})["code"], "invalid_argument")
        self.assertEqual(lookup({"key": "k" * 513})["code"], "invalid_argument")
        self.assertEqual(lookup({"key": ""})["code"], "invalid_argument")
        self.assertEqual(lookup({"key": "k", "restore_keys": [f"r{n}" for n in range(10)]})["code"], "invalid_argument")
        self.assertEqual(lookup({"key": "k", "version": "ABC"})["code"], "invalid_argument")
        self.assertEqual(lookup({"key": "k", "restore_keys": [f"r{n}" for n in range(9)]})["ok"], False)

    def test_a_damaged_archive_is_evicted_and_never_served(self):
        self.as_event(plan("push", self.default_ref))
        entry = self.save(self.a, "k")
        url = self.restore(self.b, "k")["signed_download_url"]
        path = cache_store._entry_path(entry)
        os.chmod(path, 0o600)
        with open(path, "r+b") as handle:
            handle.write(b"X")
        os.chmod(path, 0o400)
        damaged = self.transfer("get", url)
        self.assertEqual((damaged.status_code, damaged["x-ms-error-code"]), (404, "BlobNotFound"))
        entry.refresh_from_db()
        self.assertEqual(entry.state, "evicted")
        self.assertFalse(path.exists())
        self.assertFalse(self.restore(self.b, "k")["ok"])
        # The key can be saved again.
        self.assertTrue(self.ok(self.a.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})["ok"])

    def test_legacy_cache_protocol_fails_the_job_with_a_named_error(self):
        resp = self.client.get(
            "/_actions/runtime/_apis/artifactcache/cache?keys=k&version=" + VERSION,
            HTTP_AUTHORIZATION=f"Bearer {self.a.runtime_token}",
        )
        self.assertEqual((resp.status_code, resp.json()["code"]), (501, "actions_cache_legacy_protocol"))
        failure = ActionCompatFailure.objects.get(job=self.a.job)
        self.assertEqual(failure.code, "actions_cache_legacy_protocol")

    def test_the_cache_scope_of_the_runtime_token_is_required(self):
        self.as_event(plan("push", self.default_ref))
        resp = self.rpc(self.a.transfer_token, "GetCacheEntryDownloadURL", {"key": "k", "version": VERSION})
        self.assertEqual(resp.json()["code"], "unauthenticated")
        self.a.finish()
        stopped = self.rpc(self.a.runtime_token, "CreateCacheEntry", {"key": "k", "version": VERSION})
        self.assertIn(stopped.status_code, (401, 403))


class _Stream:
    def __init__(self, data):
        self.data = data

    def read(self, size):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


class CacheStoreTests(CacheCase):
    def put(self, key, scope=None, size=None, now=None):
        body = ARCHIVE if size is None else b"z" * size
        entry = cache_store.create(self.a.job, scope or self.default_ref, key, VERSION, now=now)
        cache_store.upload(entry, _Stream(body), len(body))
        return cache_store.finalize(entry, len(body))

    def test_budgets_evict_the_least_recently_used_entries_outside_their_lease(self):
        with override_settings(ACTIONS_CACHE_BYTES=100):
            self.assertEqual(cache_store.entry_limit(), 100)
            first = self.put("a", size=40)
            # 40 stored + 100 for a new open upload exceeds 100; `a` was used just now, so it is leased.
            with self.assertRaises(cache_store.Refused):
                cache_store.create(self.a.job, self.default_ref, "b", VERSION)
            later = timezone.now() + cache_store.LEASE + timedelta(seconds=1)
            second = cache_store.create(self.a.job, self.default_ref, "b", VERSION, now=later)
            first.refresh_from_db()
            self.assertEqual(first.state, "evicted")
            self.assertFalse(cache_store._entry_path(first).exists())
            # An open upload holds the whole entry limit.
            with self.assertRaises(cache_store.Refused):
                cache_store.create(self.a.job, self.default_ref, "c", VERSION, now=later)
            self.assertTrue(cache_store.abandon(second))

    def test_the_entry_count_and_the_global_cap_also_evict(self):
        older = self.put("old")
        newer = self.put("new")
        later = timezone.now() + cache_store.LEASE + timedelta(seconds=1)
        with patch.object(cache_store, "MAX_ENTRIES", 2):
            cache_store.create(self.a.job, self.default_ref, "third", VERSION, now=later)
        older.refresh_from_db(), newer.refresh_from_db()
        self.assertEqual((older.state, newer.state), ("evicted", "finalized"))
        # The global cap evicts across repositories, least recently used first.
        with override_settings(ACTIONS_CACHE_TOTAL_BYTES=cache_store.ENTRY_LIMIT * 2):
            cache_store.create(self.a.job, self.default_ref, "fourth", VERSION, now=later)
        newer.refresh_from_db()
        self.assertEqual(newer.state, "evicted")

    def test_an_active_download_survives_eviction(self):
        entry = self.put("k")
        fd = cache_store.open_archive(entry)
        try:
            self.assertTrue(cache_store.evict(entry))
            self.assertFalse(cache_store._entry_path(entry).exists())
            self.assertEqual(os.pread(fd, len(ARCHIVE), 0), ARCHIVE)
        finally:
            os.close(fd)

    def test_lookups_lease_entries_and_idle_entries_never_match(self):
        entry = self.put("k")
        later = timezone.now() + timedelta(days=1)
        found = cache_store.lookup(entry.repo_id, [entry.scope], "k", [], VERSION, now=later)
        self.assertEqual(found.pk, entry.pk)
        entry.refresh_from_db()
        self.assertEqual(entry.used_at, later)
        idle = later + cache_store.IDLE + timedelta(seconds=1)
        self.assertIsNone(cache_store.lookup(entry.repo_id, [entry.scope], "k", [], VERSION, now=idle))

    def test_finalize_refuses_an_archive_replaced_while_it_was_hashed(self):
        entry = cache_store.create(self.a.job, self.default_ref, "k", VERSION)
        cache_store.upload(entry, _Stream(ARCHIVE), len(ARCHIVE))
        real_digest = cache_store._digest

        def racing(fd, size):
            digest = real_digest(fd, size)
            cache_store.upload(entry, _Stream(ARCHIVE[::-1]), len(ARCHIVE))
            return digest

        with patch.object(cache_store, "_digest", side_effect=racing):
            with self.assertRaises(cache_store.Problem) as replaced:
                cache_store.finalize(entry, len(ARCHIVE))
        self.assertEqual(replaced.exception.code, "cache_upload_replaced")
        sealed = cache_store.finalize(entry, len(ARCHIVE))
        self.assertEqual(sealed.sha256, hashlib.sha256(ARCHIVE[::-1]).hexdigest())

    def test_reconcile_closes_expires_deletes_and_sweeps(self):
        kept = self.put("kept")
        idle = self.put("idle", scope="refs/heads/old")
        stale = cache_store.create(self.b.job, self.default_ref, "stale", VERSION)
        cache_store.upload(stale, _Stream(ARCHIVE), len(ARCHIVE))
        CacheEntry.objects.filter(pk=kept.pk).update(used_at=timezone.now() + cache_store.IDLE)
        repo_dir = cache_store._private_dir(str(kept.repo_id))
        orphan = repo_dir / "entries" / ("e" * 32)
        orphan.write_bytes(b"orphan")
        leftover = repo_dir / "incoming" / f"{'d' * 32}-{'0' * 16}"
        leftover.write_bytes(b"partial")
        self.b.finish()

        later = timezone.now() + cache_store.IDLE + timedelta(seconds=1)
        with patch.object(cache_store.timezone, "now", return_value=later):
            done = cache_store.reconcile(limit=64)
        # Abandoned `stale`, evicted `idle`, deleted both rows and swept the two unowned files.
        self.assertEqual(done, 6)
        self.assertEqual(list(CacheEntry.objects.values_list("key", "state")), [("kept", "finalized")])
        self.assertTrue(cache_store._entry_path(kept).exists())
        for path in (orphan, leftover, cache_store._entry_path(idle), cache_store._entry_path(stale)):
            self.assertFalse(path.exists(), path)
        self.assertTrue((cache_store._private_dir() / "sweep-cursor").exists())
        self.assertEqual(cache_store.reconcile(limit=64), 0)

    def test_an_idle_eviction_spares_an_entry_a_lookup_just_renewed(self):
        entry = self.put("k")
        boundary = entry.used_at + cache_store.IDLE
        real_evict = cache_store.evict

        def renewed_first(target, **options):
            # A lookup that read the clock just before the idle boundary renews the entry after
            # the reconciler selected it and before the eviction runs.
            found = cache_store.lookup(
                entry.repo_id, [entry.scope], "k", [], VERSION, now=boundary - timedelta(seconds=1)
            )
            self.assertEqual(found.pk, entry.pk)
            return real_evict(target, **options)

        later = boundary + timedelta(seconds=1)
        with (
            patch.object(cache_store.timezone, "now", return_value=later),
            patch.object(cache_store, "evict", side_effect=renewed_first),
        ):
            cache_store.reconcile(limit=64)
        entry.refresh_from_db()
        self.assertEqual(entry.state, "finalized")
        self.assertTrue(cache_store._entry_path(entry).exists())

    def test_the_reconciler_runs_the_cache_pass(self):
        stale = cache_store.create(self.b.job, self.default_ref, "stale", VERSION)
        self.b.finish()
        summary = workers.reconcile()
        self.assertGreaterEqual(summary["cache_entries"], 1)
        self.assertFalse(CacheEntry.objects.filter(pk=stale.pk).exists())

    def test_database_guards_keep_entries_consistent(self):
        entry = self.put("k")

        def refused(**changes):
            with self.assertRaises(IntegrityError), transaction.atomic():
                CacheEntry.objects.filter(pk=entry.pk).update(**changes)

        refused(key="other")
        refused(scope="refs/heads/other")
        refused(sha256="0" * 64)
        refused(state="open")
        refused(state="abandoned", closed_at=timezone.now())
        refused(used_at=entry.used_at - timedelta(seconds=1))
        # A NULL last use would match neither lookups, idle expiry nor eviction yet keep its budget.
        refused(used_at=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CacheEntry.objects.filter(pk=entry.pk).delete()
        self.assertTrue(cache_store.evict(entry))
        refused(state="finalized", closed_at=None)
        CacheEntry.objects.filter(pk=entry.pk).delete()

        def inserted(**fields):
            now = timezone.now()
            values = dict(
                repo_id=self.a.job.repo_id, job_id=self.a.job.pk, scope=self.default_ref, key="n", version=VERSION,
                token="c" * 32, created_at=now, expires_at=now + timedelta(hours=1),
            )
            values.update(fields)
            with self.assertRaises(IntegrityError), transaction.atomic():
                CacheEntry.objects.create(**values)

        inserted(state="finalized")
        inserted(version="X" * 64)
        inserted(scope="main")
        inserted(scope="refs/pull/abc/merge")
        inserted(key="a,b")
        inserted(token="short")
        # Only a running job opens an entry.
        self.b.finish()
        inserted(job_id=self.b.job.pk, key="done")
