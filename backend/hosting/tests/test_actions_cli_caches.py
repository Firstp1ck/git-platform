"""Check the examples used by gp against the repository routes and real job uploads."""

from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import override_settings

from hosting.actions import artifact_rpc, cache_management, cache_store

from .test_actions_cli_contract import EXAMPLES
from .test_actions_m6_cache import VERSION, CacheCase, plan


class CacheExamples(CacheCase):
    @override_settings(ACTIONS_CACHE_BYTES=1024**3, ACTIONS_CACHE_TOTAL_BYTES=8 * 1024**3)
    def test_member_metadata_and_replay_after_key_reuse(self):
        self.as_event(plan("push", "refs/heads/main"))
        caches = self.url + "/actions/caches"
        used = datetime.fromisoformat("2026-12-17T09:00:00.125Z")
        body = EXAMPLES["cache_delete_request"]
        receipt = EXAMPLES["cache_deleted"]
        with (
            patch.object(cache_management, "timezone") as clock,
            patch.object(cache_store, "timezone", clock),
            patch.object(artifact_rpc, "timezone", clock),
        ):
            clock.now.return_value = datetime.fromisoformat("2026-12-17T08:00:00Z")
            entry = self.save(self.a, "Linux-node-abc")
            delete = f"{caches}/{entry.pk}/delete"
            clock.now.return_value = used
            self.assertTrue(self.restore(self.b, entry.key)["ok"])
            cache_store.create(self.a.job, entry.scope, "pending", VERSION)
            self.assertEqual(self.member.get(caches).json(), EXAMPLES["cache_list"])
            self.assertEqual(self.member.get(caches + "/usage").json(), EXAMPLES["cache_usage"])
            self.error(self.post(self.owner, delete, **body), 409, "actions_cache_in_use")
            clock.now.return_value += timedelta(minutes=10)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.write(delete, **body), receipt)

        cache_store.reconcile(repo=self.repo_row)
        replacement = self.save(self.a, entry.key, b"replacement")
        self.assertNotEqual(replacement.pk, entry.pk)
        self.error(self.post(self.member, delete, **body), 403, "forbidden")
        self.assertEqual(self.write(delete, **body), receipt)
        hit = self.restore(self.b, entry.key)
        self.assertEqual(
            self.content(self.transfer("get", hit["signed_download_url"])), b"replacement"
        )
