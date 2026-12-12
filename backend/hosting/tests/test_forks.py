from contextlib import contextmanager
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError

from hosting import forks
from hosting.errors import Unavailable
from hosting.models import Fork, Receipt, Repository

from .base import client_for, git
from .test_discovery import API, EXPLORE, DiscoveryCase
from .test_reviews import key

PENDING = API + "/account/forks"


class ForkTests(DiscoveryCase):
    def setUp(self):
        super().setUp()
        self.publish()
        self.create_url = self.url + "/forks"
        self.data = {"name": "copy", "request_id": key()}
        self.target = self.bare.parent / "2.git"
        self.cancel_url = PENDING + "/2/cancel"
        self.cancel_data = {"name": "copy", "request_id": key()}

    def fork(self, **data):
        return self.write(self.member, self.create_url, **{**self.data, **data})

    def cancel(self, client=None, **data):
        return self.write(client or self.member, self.cancel_url, **{**self.cancel_data, **data})

    def interrupted(self):
        with patch("hosting.forks.transfer", side_effect=Unavailable("Git timeout")):
            self.error(self.fork(), 503, "service_unavailable")
        self.assertFalse(self.target.exists())

    def published_before_commit(self):
        with patch.object(Receipt, "save", side_effect=OperationalError):
            self.error(self.fork(), 503, "service_unavailable")
        self.assertTrue(self.target.is_dir())
        self.assertFalse(Fork.objects.get().target.ready)
        self.assertEqual([r["id"] for r in self.member.get(API + "/repos").json()["items"]], [1])
        self.error(self.member.get(API + "/resolve/alex/copy"), 404, "repository_not_found")
        self.error(self.post(self.member, API + "/repos", name="copy"), 409, "repo_exists")

    def test_copy_only_shared_refs_into_independent_private_repository(self):
        git(self.bare, "tag", "-a", "release", self.head, "-m", "release")
        git(self.bare, "config", "custom.private", "source")
        private = git(self.bare, "commit-tree", self.head + "^{tree}", "-m", "secret")
        git(self.bare, "update-ref", "refs/private/secret", private)
        self.create()
        self.assertEqual(self.fork().json(), {"id": 2})
        self.assertEqual(
            git(self.target, "show-ref"), git(self.bare, "show-ref", "--heads", "--tags")
        )
        git(self.target, "cat-file", "-e", private, success=False)
        git(self.target, "config", "--get", "custom.private", success=False)
        self.assertFalse((self.target / "objects/info/alternates").exists())
        self.assertTrue(all(p.stat().st_nlink == 1 for p in self.target.rglob("*") if p.is_file()))
        target = API + "/repos/2"
        self.assertEqual(self.member.get(target).json()["visibility"], "private")
        self.assertEqual(self.member.get(target + "/pulls").json(), {"items": []})
        self.error(self.owner.get(target), 404, "repository_not_found")
        self.assertEqual(self.member.get(target + "/social").json()["source"]["id"], 1)
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        self.assertEqual(self.fork().json(), {"id": 2})
        self.assertEqual(git(self.target, "rev-parse", "main"), self.base)
        self.error(self.cancel(), 404, "not_found")
        self.write(self.member, target + "/visibility", visibility="public", confirm="alex/copy")
        self.assertEqual(self.client.get(EXPLORE + "?kind=fork").json()["items"][0]["id"], 2)
        self.assertIsNone(self.scoped("alex", repo="2").get(target + "/social").json()["source"])
        self.publish("private")
        self.error(self.fork(), 403, "forbidden")
        call_command("revoke", "lab/relay", "alex")
        self.error(self.fork(), 404, "repository_not_found")
        self.assertEqual(self.client.get(EXPLORE + "?kind=fork").json()["items"], [])
        self.assertEqual(self.client.get(EXPLORE + "?kind=original").json()["items"][0]["id"], 2)
        social = self.member.get(target + "/social").json()
        self.assertIsNone(social["source"])
        self.assertTrue(social["can_fork"])
        self.assertEqual(git(self.target, "rev-parse", "main"), self.base)

    def test_empty_source_and_overflow(self):
        with patch("hosting.forks.GIT_LIMIT", 16):
            result = self.fork()
        self.error(result, 413, "limit_exceeded")
        self.assertIn("Cancel", result.json()["detail"])
        self.assertEqual(self.member.get(PENDING).json()["items"][0]["id"], 2)
        for branch in ("main", "fix/http"):
            git(self.bare, "update-ref", "-d", "refs/heads/" + branch)
        self.assertEqual(self.fork().json(), {"id": 2})
        self.assertEqual(git(self.target, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(git(self.target, "for-each-ref"), "")

    def test_retry_after_publication_recopies_from_current_public_source(self):
        self.published_before_commit()
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        fresh = client_for("alex")
        (entry,) = fresh.get(PENDING).json()["items"]
        result = self.post(
            fresh,
            f"/api/v1/repos/{entry['source']['id']}/forks",
            name=entry["name"],
            request_id=entry["request_id"],
        )
        self.assertEqual(result.json(), {"id": 2})
        self.assertEqual(git(self.target, "rev-parse", "main"), self.head)
        self.assertEqual(fresh.get(PENDING).json(), {"items": [], "next": None})

    def test_pending_identity_cross_operation_collision_and_retirement(self):
        self.published_before_commit()
        self.error(self.fork(name="changed"), 409, "request_id_conflict")
        self.error(self.fork(request_id=key()), 409, "repo_exists")
        self.error(
            self.write(
                self.member, API + "/account/profile", bio="", request_id=self.data["request_id"]
            ),
            409,
            "request_id_conflict",
        )
        self.error(self.cancel(request_id=self.data["request_id"]), 409, "request_id_conflict")
        self.error(self.cancel(name="Copy"), 400, "invalid_input")
        self.publish("private")
        hidden = self.member.get(PENDING).json()["items"]
        self.assertEqual(hidden, [{"id": 2, "source": None, **self.data}])
        self.assertFalse(self.owner.get(PENDING).json()["items"])
        with patch.object(Receipt, "save", side_effect=OperationalError):
            self.error(self.cancel(), 503, "service_unavailable")
        self.assertFalse(self.target.exists())
        self.assertEqual(self.member.get(PENDING).json()["items"], hidden)
        self.assertEqual(self.cancel().json(), {"ok": True})
        replacement = self.post(self.member, API + "/repos", name="copy").json()
        self.assertNotEqual(replacement["id"], 2)
        self.assertEqual(self.cancel().json(), {"ok": True})
        self.error(self.fork(), 403, "forbidden")
        self.publish()
        self.error(self.fork(), 409, "request_id_conflict")
        self.assertEqual(self.member.get(API + "/resolve/alex/copy").json(), replacement)

    def test_lock_contention_owner_checks_and_completion_while_waiting(self):
        self.interrupted()
        with forks.target_lock(2), patch("hosting.forks.LOCK_TIMEOUT", 0.02):
            self.error(self.cancel(self.owner), 404, "not_found")
            self.error(self.cancel(), 503, "service_unavailable")
            self.error(self.fork(), 503, "service_unavailable")
        lock = forks.target_lock

        @contextmanager
        def finish_first(target_id):
            with patch("hosting.forks.target_lock", lock):
                self.assertEqual(self.fork().json(), {"id": 2})
            with lock(target_id) as root:
                yield root

        with patch("hosting.forks.target_lock", finish_first):
            self.error(self.cancel(), 404, "not_found")
        self.assertEqual(git(self.target, "rev-parse", "main"), self.base)

    def test_ambiguous_directory_and_symlink_never_removed_or_adopted(self):
        self.interrupted()
        self.target.symlink_to(self.bare)
        self.error(self.fork(), 503, "service_unavailable")
        self.error(self.cancel(), 503, "service_unavailable")
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        self.target.mkdir(mode=0o700)
        marker = self.target / forks.MARKER
        marker.write_text("x" * 32)
        self.error(self.cancel(), 503, "service_unavailable")
        self.error(self.fork(), 503, "service_unavailable")
        self.assertEqual(marker.read_text(), "x" * 32)

    def test_private_interval_and_final_credential_recheck(self):
        transfer = forks.transfer

        def changed(source, stage):
            transfer(source, stage)
            self.publish("private")
            self.publish()

        with patch("hosting.forks.transfer", changed):
            self.error(self.fork(), 503, "service_unavailable")
        self.assertFalse(self.target.exists())

        def revoked(source, stage):
            transfer(source, stage)
            call_command("revoke_token", "alex")

        with patch("hosting.forks.transfer", revoked):
            self.error(self.fork(), 401, "invalid_credentials")
        self.assertFalse(self.target.exists())
        self.assertFalse(Repository.objects.get(pk=2).ready)

    def test_final_denial_hides_copy_and_keeps_cancellation_available(self):
        transfer = forks.transfer

        def changed(source, stage):
            transfer(source, stage)
            self.publish("private")

        for status, code in ((403, "forbidden"), (404, "repository_not_found")):
            with patch("hosting.forks.transfer", changed):
                self.error(self.fork(), status, code)
            self.assertFalse(self.target.exists())
            self.assertIsNone(self.member.get(PENDING).json()["items"][0]["source"])
            if status == 403:
                call_command("revoke", "lab/relay", "alex")
                self.publish()
        self.assertEqual(self.cancel().json(), {"ok": True})

    def test_fork_and_rename_share_pending_and_alias_namespace(self):
        self.interrupted()
        repo = self.post(self.member, API + "/repos", name="other").json()
        rename = API + f"/repos/{repo['id']}/rename"
        self.error(self.write(self.member, rename, name="copy"), 409, "repo_exists")
        self.assertEqual(self.write(self.member, rename, name="third").json(), {"ok": True})
        self.error(self.fork(request_id=key(), name="other"), 409, "repo_exists")
        self.assertEqual(self.fork().json(), {"id": 2})
