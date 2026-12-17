"""Member cache inspection and administrator eviction through the repository API."""

from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from hosting.actions import cache_management, cache_store
from hosting.models import Audit, CacheEntry, Receipt, Repository

from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_actions_m6_cache import ARCHIVE, VERSION, CacheCase, plan
from .test_reviews import key


class CacheManagementTests(CacheCase):
    def setUp(self):
        super().setUp()
        self.as_event(plan("push", self.default_ref))
        self.caches = self.url + "/actions/caches"
        self.usage = self.caches + "/usage"
        self.entry = self.save(self.a, "dependencies")
        self.delete = f"{self.caches}/{self.entry.pk}/delete"

    def at(self, instant):
        return patch.object(cache_management.timezone, "now", return_value=instant)

    def test_restore_renews_protection_after_listing(self):
        # Advance the cache clocks alone so the worker's short-lived grant stays valid.
        with (
            patch.object(cache_management, "timezone") as clock,
            patch.object(cache_store, "timezone", clock),
        ):
            clock.now.return_value = self.entry.used_at + timedelta(minutes=10)
            response = self.member.get(self.caches)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertFalse(response.json()["items"][0]["protected"])
            hit = self.restore(self.b, self.entry.key)
            self.error(
                self.post(self.owner, self.delete, request_id=key()), 409, "actions_cache_in_use"
            )
            download = self.transfer("get", hit["signed_download_url"])
            self.assertEqual(self.content(download), ARCHIVE)

    def test_metadata_and_deadlines_do_not_renew_use(self):
        def stamp(instant):
            precision = "milliseconds" if instant.microsecond else "seconds"
            return instant.isoformat(timespec=precision).replace("+00:00", "Z")

        used = self.entry.used_at
        lease = used + timedelta(minutes=10)
        expiry = used + timedelta(days=7)
        tick = timedelta(microseconds=1)
        for now, protected, expired in (
            (lease - tick, True, False),
            (lease, False, False),
            (expiry - tick, False, False),
            (expiry, False, True),
        ):
            with self.at(now):
                self.assertEqual(
                    self.member.get(self.caches).json(),
                    {
                        "items": [
                            {
                                "id": self.entry.pk,
                                "key": "dependencies",
                                "scope": self.default_ref,
                                "version": VERSION,
                                "size": len(ARCHIVE),
                                "finalized_at": stamp(used),
                                "used_at": stamp(used),
                                "expires_at": stamp(expiry),
                                "protected_until": stamp(lease),
                                "expired": expired,
                                "protected": protected,
                            }
                        ],
                        "next": None,
                    },
                )
                self.assertEqual(self.member.get(self.usage).json()["stored_bytes"], len(ARCHIVE))
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.used_at, used)

    def test_pages_exclude_open_and_closed_entries_and_usage_counts_all_held_bytes(self):
        ids = []
        for i in range(50):
            row = cache_store.create(self.a.job, self.default_ref, str(i), VERSION)
            CacheEntry.objects.filter(pk=row.pk).update(
                state="finalized",
                size=1,
                sha256="a" * 64,
                used_at=row.created_at,
                finalized_at=row.created_at,
            )
            ids.append(row.pk)
        closed = cache_store.create(self.a.job, self.default_ref, "closed", VERSION)
        cache_store.abandon(closed)
        cache_store.create(self.a.job, self.default_ref, "pending", VERSION)
        with patch.object(cache_management, "timezone") as clock:
            clock.now.return_value = self.entry.used_at + timedelta(days=8)
            first = self.member.get(self.caches).json()
            clock.now.assert_called_once_with()
        self.assertEqual([row["id"] for row in first["items"]], ids[::-1])
        self.assertEqual(first["next"], ids[0])
        last = self.member.get(self.caches, {"before": first["next"]}).json()
        self.assertEqual([row["id"] for row in last["items"]], [self.entry.pk])
        self.assertIsNone(last["next"])
        with (
            self.at(self.entry.used_at + timedelta(days=8)),
            override_settings(ACTIONS_CACHE_BYTES=4096, ACTIONS_CACHE_TOTAL_BYTES=2048),
        ):
            self.assertEqual(
                self.member.get(self.usage).json(),
                {
                    "stored_count": 51,
                    "stored_bytes": len(ARCHIVE) + 50,
                    "reserved_count": 1,
                    "reserved_bytes": 2048,
                    "entry_limit_bytes": 2048,
                    "repository_limit_bytes": 4096,
                    "repository_limit_entries": 512,
                    "installation_limit_bytes": 2048,
                },
            )

    def test_membership_scopes_and_revocation(self):
        self.error(self.post(self.member, self.delete, request_id=key()), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "reader")
        session = sign_in()
        for client in (
            self.member,
            bearer(self.post(session, TOKENS, **issuance("read")).json()["token"]),
            bearer(self.post(session, TOKENS, **issuance("write")).json()["token"]),
        ):
            for url in (self.caches, self.usage):
                self.assertEqual(client.get(url).status_code, 200)
            self.error(self.post(client, self.delete, request_id=key()), 403, "forbidden")
        call_command("revoke", "lab/relay", "alex")
        Repository.objects.filter(pk=self.repo_row.pk).update(visibility="public")
        for url in (self.caches, self.usage):
            self.error(self.member.get(url), 403, "forbidden")
            self.error(self.client.get(url), 401, "auth_required")
            self.error(bearer(self.a.runtime_token).get(url), 401, "invalid_credentials")

    def test_strict_inputs_and_repository_isolation(self):
        for suffix in ("?before=0", "?before=1&before=2", "?limit=1"):
            self.error(self.owner.get(self.caches + suffix), 400, "invalid_input")
        self.error(self.owner.get(self.usage + "?before=1"), 400, "invalid_input")
        self.error(
            self.post(self.owner, self.delete, request_id=key(), force="1"), 400, "invalid_input"
        )
        self.error(
            self.post(self.owner, self.delete + "?force=1", request_id=key()), 400, "invalid_input"
        )
        self.error(self.post(self.owner, self.delete), 400, "invalid_input")
        other = self.post(self.owner, "/api/v1/repos", name="second").json()
        caches = f"/api/v1/repos/{other['id']}/actions/caches"
        self.assertEqual(self.owner.get(caches).json(), {"items": [], "next": None})
        self.assertEqual(self.owner.get(caches + "/usage").json()["stored_count"], 0)
        self.error(
            self.post(self.owner, f"{caches}/{self.entry.pk}/delete", request_id=key()),
            404,
            "not_found",
        )
        pending = cache_store.create(self.a.job, self.default_ref, "open", VERSION)
        for pk in (pending.pk, pending.pk + 1):
            self.error(
                self.post(self.owner, f"{self.caches}/{pk}/delete", request_id=key()),
                404,
                "not_found",
            )

    def test_lease_boundary_receipt_and_replacement(self):
        path = cache_store._entry_path(self.entry)
        request_id = key()
        boundary = self.entry.used_at + timedelta(minutes=10)
        with self.at(boundary - timedelta(microseconds=1)):
            self.error(
                self.post(self.owner, self.delete, request_id=request_id),
                409,
                "actions_cache_in_use",
            )
        receipt = {"id": self.entry.pk}
        with self.at(boundary), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.write(self.delete, request_id=request_id), receipt)
            self.assertTrue(path.exists())
        self.assertFalse(path.exists())
        self.assertEqual(self.member.get(self.usage).json()["stored_count"], 0)
        self.error(self.post(self.owner, self.delete, request_id=key()), 404, "not_found")
        cache_store.reconcile(repo=self.repo_row)
        self.assertFalse(CacheEntry.objects.filter(pk=self.entry.pk).exists())
        replacement = self.save(self.a, self.entry.key, b"replacement")
        self.assertEqual(self.write(self.delete, request_id=request_id), receipt)
        target = f"{self.caches}/{replacement.pk}/delete"
        self.error(self.post(self.owner, target, request_id=request_id), 409, "request_id_conflict")
        self.assertEqual(cache_store._entry_path(replacement).read_bytes(), b"replacement")
        audit = Audit.objects.get(repo=self.repo_row, action="Delete Actions cache")
        self.assertEqual(audit.subject, str(self.entry.pk))
        scoped = bearer(self.post(sign_in(), TOKENS, **issuance("write")).json()["token"])
        self.error(self.post(scoped, self.delete, request_id=request_id), 403, "forbidden")
        call_command("revoke_token", "lab")
        self.error(
            self.post(self.owner, self.delete, request_id=request_id), 401, "invalid_credentials"
        )

    def test_receipt_failure_rolls_back_eviction_and_audit(self):
        request_id = key()
        with (
            self.at(self.entry.used_at + timedelta(minutes=10)),
            self.captureOnCommitCallbacks(execute=True),
            patch.object(Receipt, "save", side_effect=RuntimeError("write failed")),
            self.assertRaisesRegex(RuntimeError, "write failed"),
        ):
            self.post(self.owner, self.delete, request_id=request_id)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.state, self.entry.closed_at), ("finalized", None))
        self.assertEqual(cache_store._entry_path(self.entry).read_bytes(), ARCHIVE)
        self.assertFalse(Audit.objects.filter(action="Delete Actions cache").exists())
        self.assertFalse(Receipt.objects.filter(request_id=request_id).exists())

    def test_unlink_failure_leaves_only_a_sweepable_orphan(self):
        path = cache_store._entry_path(self.entry)
        with (
            self.at(self.entry.used_at + timedelta(minutes=10)),
            patch.object(cache_store, "_unlink", side_effect=OSError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.write(self.delete), {"id": self.entry.pk})
        self.assertTrue(path.exists())
        self.assertEqual(self.member.get(self.caches).json()["items"], [])
        cache_store.reconcile(repo=self.repo_row)
        self.assertFalse(path.exists())
