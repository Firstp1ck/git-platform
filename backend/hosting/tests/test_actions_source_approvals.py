"""Two independent owner decisions on real private repositories."""

from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.test import Client
from django.utils import timezone

from hosting.access import digest
from hosting.actions.source_approvals import current_agreement
from hosting.models import (
    ActionSourceApproval,
    Audit,
    Grant,
    Issuance,
    Receipt,
    Repository,
    RepositoryMode,
    Team,
    TeamMember,
    Token,
)

from .base import git
from .test_actions_m1 import ActionsM1Case
from .test_reviews import key

WORKFLOW = """on: workflow_dispatch
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""


class SourceApprovalCase(ActionsM1Case):
    def setUp(self):
        super().setUp()
        self.path = ".github/workflows/ci.yml"
        self.commit_files({self.path: WORKFLOW})
        response = self.approve_req(self.path)
        self.assertEqual(response.status_code, 200, response.content)
        self.policy = response.json()
        self.consumer_url = self.actions_url + "/source-approvals"
        self.create_source(self.member)

    def create_source(self, client):
        self.source_client = client
        self.source_id = self.post(client, "/api/v1/repos", name="source").json()["id"]
        self.source_url = f"/api/v1/repos/{self.source_id}/actions/source-approvals"
        self.source_bare = self.root / "repos" / f"{self.source_id}.git"
        git(self.work, "push", str(self.source_bare), f"{self.base}:refs/heads/main")
        self.pins = dict(
            source_commit=self.base,
            policy=str(self.policy["id"]),
            workflow_commit=self.policy["source_commit"],
            fingerprint=self.policy["approval_fingerprint"],
        )

    def offer_source(self, **overrides):
        data = dict(self.pins, consumer_repo=str(self.repo_row.pk))
        return self.write(self.source_url, self.source_client, **(data | overrides))

    def accept_source(self, approval_id, **overrides):
        data = dict(self.pins, source_repo=str(self.source_id))
        return self.write(f"{self.consumer_url}/{approval_id}/accept", **(data | overrides))

    def approved_source(self):
        return self.accept_source(self.offer_source()["id"])


class SourceApprovalTests(SourceApprovalCase):
    def test_two_decisions_and_history(self):
        offer = self.offer_source()
        self.assertEqual(offer["status"], "pending")
        self.assertEqual(offer["source_owner"], self.member_user.pk)
        self.assertEqual(offer["consumer_owner"], self.owner_user.pk)
        self.assertEqual(offer["path"], self.path)
        self.assertIsNone(current_agreement(offer["id"]))
        self.assertEqual(self.owner.get(self.consumer_url).json()["items"], [offer])
        self.assertEqual(self.owner.get(self.source_url).status_code, 404)
        accepted = self.accept_source(offer["id"])
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(current_agreement(offer["id"]).source_commit, self.base)
        self.assertEqual(self.member.get(self.source_url).json()["items"], [accepted])
        later = self.offer_source()
        page = self.owner.get(self.consumer_url, {"before": later["id"]}).json()
        self.assertEqual(page, {"items": [accepted], "next": None})
        self.assertEqual(self.owner.get(self.consumer_url).json()["items"], [later, accepted])
        self.assertEqual(Audit.objects.filter(action__endswith="Actions source").count(), 3)

    def test_same_owner_needs_separate_requests_and_exact_repository(self):
        self.create_source(self.owner)
        request_id = key()
        offer = self.offer_source(request_id=request_id)
        pk = offer["id"]
        self.assertIsNone(current_agreement(pk))
        self.assertEqual(self.member.get(self.source_url).status_code, 404)
        data = dict(self.pins, request_id=request_id, source_repo=str(self.source_id))
        url = f"{self.consumer_url}/{pk}/accept"
        self.error(self.post(self.owner, url, **data), 409, "request_id_conflict")
        data["request_id"] = key()
        self.assertEqual(
            self.post(self.owner, f"{self.source_url}/{pk}/accept", **data).status_code, 404
        )
        self.assertEqual(self.accept_source(pk)["status"], "accepted")
        other = self.post(self.owner, "/api/v1/repos", name="other").json()["id"]
        unrelated = f"/api/v1/repos/{other}/actions/source-approvals"
        self.assertEqual(self.owner.get(unrelated).json()["items"], [])
        self.assertEqual(
            self.post(self.owner, f"{unrelated}/{pk}/revoke", request_id=key()).status_code, 404
        )
        self.assertIsNotNone(current_agreement(pk))

    def test_only_unrestricted_owners(self):
        pk = self.offer_source()["id"]
        url = f"{self.consumer_url}/{pk}/accept"
        data = dict(self.pins, request_id=key(), source_repo=str(self.source_id))
        for scope in Token.Scope.READ, Token.Scope.WRITE:
            raw = scope[0] * 43
            Token.objects.create(
                user=self.owner_user,
                repo=self.repo_row,
                scope=scope,
                digest=digest(raw),
                issuance=Issuance.objects.create(user=self.owner_user, identifier=key()),
            )
            restricted = Client(HTTP_AUTHORIZATION=f"Bearer {raw}", HTTP_HOST="127.0.0.1:8000")
            self.assertEqual(restricted.get(self.consumer_url).status_code, 403)
            self.assertEqual(self.post(restricted, url, **data).status_code, 403)
        self.assertEqual(self.member.get(self.consumer_url).status_code, 403)
        self.assertEqual(self.post(self.member, url, **data).status_code, 403)
        self.assertEqual(
            self.post(
                self.member, f"{self.consumer_url}/{pk}/revoke", request_id=key()
            ).status_code,
            403,
        )
        self.assertIsNone(current_agreement(pk))

    def test_accept_rejects_mutation_and_repetition(self):
        pk = self.offer_source()["id"]
        url = f"{self.consumer_url}/{pk}/accept"
        data = dict(self.pins, request_id=key(), source_repo=str(self.source_id))
        for field, value in dict(
            source_repo="999",
            policy="999",
            source_commit="a" * 40,
            workflow_commit="b" * 40,
            fingerprint="c" * 64,
        ).items():
            self.error(
                self.post(self.owner, url, **(data | {field: value})), 409, "actions_source_changed"
            )
        self.assertIsNone(current_agreement(pk))
        accepted = self.accept_source(pk, request_id=data["request_id"])
        self.error(
            self.post(self.owner, url, **(data | {"request_id": key()})),
            409,
            "actions_source_changed",
        )
        self.error(
            self.post(self.owner, url, **(data | {"policy": "123"})), 409, "request_id_conflict"
        )
        self.assertEqual(self.post(self.owner, url, **data).json(), accepted)

    def test_hidden_commit_and_non_commit_rejected_tag_history_allowed(self):
        git(self.work, "push", str(self.source_bare), "HEAD:refs/git-platform/private")
        hidden = git(self.work, "rev-parse", "HEAD")
        tree = git(self.work, "rev-parse", "HEAD^{tree}")
        git(self.source_bare, "tag", "-a", "release", "-m", "tag", self.base)
        tag = git(self.source_bare, "rev-parse", "refs/tags/release")
        data = dict(self.pins, consumer_repo=str(self.repo_row.pk), request_id=key())
        for oid in [hidden, tree, tag, "0" * 40, self.base.upper(), self.base[:8], "main", 42]:
            response = self.post(self.member, self.source_url, **(data | {"source_commit": oid}))
            self.assertEqual(response.status_code, 400, response.content)
        git(self.source_bare, "update-ref", "-d", "refs/heads/main")
        self.assertEqual(self.offer_source()["source_commit"], self.base)
        git(self.source_bare, "update-ref", "refs/heads/new", hidden)
        git(self.source_bare, "update-ref", "-d", "refs/tags/release")
        self.assertEqual(self.offer_source()["source_commit"], self.base)

    def test_stale_policy_replay_and_either_side_revocation(self):
        offer_id, accept_id = key(), key()
        offer = self.offer_source(request_id=offer_id)
        pk = offer["id"]
        accepted = self.accept_source(pk, request_id=accept_id)
        pending = self.offer_source()["id"]
        self.write(f"{self.actions_url}/{self.policy['id']}/disable")
        self.assertIsNone(current_agreement(pk))
        self.assertEqual(
            [r["status"] for r in self.owner.get(self.consumer_url).json()["items"]],
            ["stale", "stale"],
        )
        self.assert_stale(pending)
        self.error(
            self.post(
                self.member,
                self.source_url,
                **self.pins,
                consumer_repo=str(self.repo_row.pk),
                request_id=key(),
            ),
            409,
            "actions_policy_changed",
        )
        Grant.objects.filter(repo=self.repo_row, user=self.member_user).delete()
        for url, client, approval_id in [
            (self.source_url, self.member, pk),
            (self.consumer_url, self.owner, pending),
        ]:
            path = f"{url}/{approval_id}/revoke"
            rid = key()
            revoked = self.write(path, client, request_id=rid)
            self.assertEqual(revoked["status"], "revoked")
            self.assertEqual(self.write(path, client, request_id=rid), revoked)
            self.error(self.post(client, path, request_id=key()), 409, "actions_source_changed")
        self.assertEqual(self.offer_source(request_id=offer_id), offer)
        self.assertEqual(self.accept_source(pk, request_id=accept_id), accepted)
        self.assertIsNone(current_agreement(pk))
        self.assert_stale(pending)

    def assert_stale(self, pk):
        self.error(
            self.post(
                self.owner,
                f"{self.consumer_url}/{pk}/accept",
                **self.pins,
                source_repo=str(self.source_id),
                request_id=key(),
            ),
            409,
            "actions_source_changed",
        )

    def test_team_membership_and_active_identity(self):
        Grant.objects.filter(repo=self.repo_row, user=self.member_user).delete()
        data = dict(self.pins, consumer_repo=str(self.repo_row.pk), request_id=key())
        self.assertEqual(self.post(self.member, self.source_url, **data).status_code, 404)
        team = Team.objects.create(repo=self.repo_row, name="review", role="reader")
        member = TeamMember.objects.create(team=team, user=self.member_user)
        pk = self.approved_source()["id"]
        pending = self.offer_source()["id"]
        self.member_user.is_active = False
        self.member_user.save(update_fields=["is_active"])
        self.assertIsNone(current_agreement(pk))
        self.assert_stale(pending)
        self.member_user.is_active = True
        self.member_user.save(update_fields=["is_active"])
        self.assertIsNotNone(current_agreement(pk))
        member.delete()
        self.assertIsNone(current_agreement(pk))
        self.assert_stale(pending)
        self.write(f"{self.consumer_url}/{pk}/revoke")

    def test_generation_changes_on_either_side(self):
        for repo_id in self.source_id, self.repo_row.pk:
            for mode in False, True:
                pk = self.approved_source()["id"]
                pending = self.offer_source()["id"]
                if mode:
                    RepositoryMode.objects.filter(repo_id=repo_id).update(version=F("version") + 1)
                else:
                    Repository.objects.filter(pk=repo_id).update(
                        visibility_version=F("visibility_version") + 1
                    )
                self.assertIsNone(current_agreement(pk))
                self.assert_stale(pending)
                self.assertEqual(
                    self.member.get(self.source_url).json()["items"][0]["status"], "stale"
                )
                self.write(f"{self.consumer_url}/{pk}/revoke")

    def test_revocation_is_final_and_new_consent_has_its_own_id(self):
        pk = self.approved_source()["id"]
        self.write(f"{self.consumer_url}/{pk}/revoke")
        newer = self.approved_source()["id"]
        self.assertNotEqual(pk, newer)
        self.assertIsNone(current_agreement(pk))
        self.assertIsNotNone(current_agreement(newer))
        self.write(f"{self.source_url}/{newer}/revoke", self.member)
        self.assertIsNone(current_agreement(newer))

    def test_audit_and_receipt_failure_roll_back_decisions(self):
        for model in Audit, Receipt:
            rid = key()
            with (
                patch.object(model, "save", side_effect=RuntimeError("write failed")),
                self.assertRaises(RuntimeError),
            ):
                self.offer_source(request_id=rid)
            self.assertFalse(ActionSourceApproval.objects.exists())
            self.assertFalse(Receipt.objects.filter(request_id=rid).exists())
            self.assertFalse(Audit.objects.filter(action="Offer Actions source").exists())
        pk = self.offer_source()["id"]
        with (
            patch.object(Receipt, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.accept_source(pk)
        self.assertFalse(Audit.objects.filter(action="Accept Actions source").exists())
        self.assertIsNone(ActionSourceApproval.objects.get(pk=pk).accepted_at)

    def test_sql_rejects_invalid_offers_mutations_replacement_and_revival(self):
        pk = self.offer_source()["id"]
        rows = ActionSourceApproval.objects.filter(pk=pk)
        values = rows.values().get()
        del values["id"]
        for bad in [
            {"accepted_at": timezone.now()},
            {"revoked_at": timezone.now()},
            {"source_commit": "A" * 40},
            {"source_commit": "1" * 40 + "\0"},
            {"consumer_repo_id": self.source_id},
            {"source_owner_id": self.owner_user.pk},
            {"consumer_mode_version": 0},
            {"source_visibility_version": 999},
        ]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                ActionSourceApproval.objects.create(**(values | bad))
        for bad in [
            {"id": pk + 1},
            {"policy_id": 999},
            {"source_commit": "a" * 40},
            {"revoked_at": timezone.now()},
            {"revoked_by_id": self.owner_user.pk},
            {
                "revoked_at": timezone.now(),
                "revoked_from_id": self.source_id,
                "revoked_by_id": self.owner_user.pk,
            },
            {"accepted_at": timezone.now(), "revoked_at": timezone.now()},
        ]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                rows.update(**bad)
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT OR REPLACE INTO hosting_actionsourceapproval SELECT * FROM hosting_actionsourceapproval"
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.delete()
        self.accept_source(pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(accepted_at=None)
        self.write(f"{self.consumer_url}/{pk}/revoke")
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(revoked_at=None, revoked_from=None, revoked_by=None)

    def test_policy_and_audience_checked_again_after_git(self):
        from hosting.actions import source_approvals

        check_commit = source_approvals._check_commit

        def change_generation(work, oid):
            check_commit(work, oid)
            RepositoryMode.objects.filter(repo=self.repo_row).update(version=F("version") + 1)

        with patch.object(source_approvals, "_check_commit", change_generation):
            self.error(
                self.post(
                    self.member,
                    self.source_url,
                    **self.pins,
                    consumer_repo=str(self.repo_row.pk),
                    request_id=key(),
                ),
                409,
                "actions_source_changed",
            )
        self.assertFalse(ActionSourceApproval.objects.exists())

    def test_private_only_replay_survives_ref_loss_and_audience_change(self):
        rid = key()
        offer = self.offer_source(request_id=rid)
        pk = offer["id"]
        git(self.source_bare, "update-ref", "-d", "refs/heads/main")
        Repository.objects.filter(pk=self.source_id).update(visibility="public")
        self.assertEqual(self.offer_source(request_id=rid), offer)
        self.assert_stale(pk)
        data = dict(self.pins, consumer_repo=str(self.repo_row.pk), request_id=key())
        self.error(self.post(self.member, self.source_url, **data), 409, "actions_source_changed")
        self.write(f"{self.consumer_url}/{pk}/revoke")
        Repository.objects.filter(pk=self.source_id).update(visibility="private")
        Repository.objects.filter(pk=self.repo_row.pk).update(visibility="public")
        self.error(self.post(self.member, self.source_url, **data), 404, "not_found")

    def test_new_enabled_revision_invalidates_same_fingerprint(self):
        pk = self.approved_source()["id"]
        again = self.approve_req(self.path, version=1).json()
        self.assertEqual(again["approval_fingerprint"], self.pins["fingerprint"])
        self.assertIsNone(current_agreement(pk))
        data = dict(self.pins, consumer_repo=str(self.repo_row.pk), request_id=key())
        self.error(self.post(self.member, self.source_url, **data), 409, "actions_policy_changed")
        for field, value in [("fingerprint", "a" * 64), ("workflow_commit", "1" * 40)]:
            data["policy"] = str(again["id"])
            self.error(
                self.post(self.member, self.source_url, **(data | {field: value})),
                409,
                "actions_policy_changed",
            )

    def test_owner_binding_and_stale_sql_acceptance(self):
        pk = self.offer_source()["id"]
        rows = ActionSourceApproval.objects.filter(pk=pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(source_owner=self.owner_user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Repository.objects.filter(pk=self.source_id).update(owner=self.owner_user)
        Grant.objects.filter(repo=self.repo_row, user=self.member_user).delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(accepted_at=timezone.now())
