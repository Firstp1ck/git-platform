import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction

from hosting import events, reviews
from hosting.models import (
    Activity,
    Audit,
    Delivery,
    Grant,
    Issue,
    Notice,
    Pull,
    Repository,
    Token,
)

from .base import git
from .test_accounts import (
    NEW_PASSWORD,
    PASSWORD,
    RECOVER,
    RECOVERY,
    TOKENS,
    bearer,
    issuance,
    sign_in,
)
from .test_automation import AutomationCase
from .test_reviews import key

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "wiki/fixtures/integrations.json").read_text()
)


class IntegrationCase(AutomationCase):
    def setUp(self):
        super().setUp()
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "targets.json"
        self.config.touch(mode=0o600)
        self.target = dict(
            name="builds",
            generation=2,
            host="builds.example.org",
            port=443,
            address="1.1.1.1",
            path="/events",
            key=secrets.token_hex(32),
        )
        self.configure(self.target)
        self.enterContext(
            patch.dict(
                os.environ, GIT_PLATFORM_DESTINATIONS=str(self.config), GIT_PLATFORM_DELIVERY="1"
            )
        )
        self.integration = self.url + "/integrations"
        self.hooks = self.integration + "/hooks"
        self.deliveries = self.integration + "/deliveries"
        self.policy = self.integration + "/contribution-policy"
        self.proposals = self.integration + "/contributions"
        self.issues = self.url + "/issues"
        self.issue = dict(EXAMPLES["issue_submit"], visibility_version="0")
        self.proposal = dict(
            EXAMPLES["submit"], visibility_version="0", head="fix/http", **self.tips
        )
        self.sponsor = User.objects.get(username="alex")

    def configure(self, *rows):
        self.config.write_text(json.dumps(dict(destinations=rows)))

    def confirmation(self, selected="issue.opened", name="builds"):
        data = self.owner.get(self.hooks).json()
        target = next(t for t in data["destinations"] if t["name"] == name)
        return dict(
            target,
            generation=str(target["generation"]),
            events=selected,
            visibility=data["visibility"],
            visibility_version=str(data["visibility_version"]),
            request_id=key(),
        )

    def subscribe(self, *args):
        return self.write(self.hooks, **self.confirmation(*args))["id"]

    def open_issue(self, **extra):
        return self.write(self.issues, title="Ordinary", body="private", **extra)

    def change_visibility(self, value):
        self.write(self.url + "/visibility", visibility=value, confirm="lab/relay")

    def declare(self, data=None, client=None):
        pk = self.write(self.proposals, client or self.member, **(data or self.issue))["id"]
        return f"{self.proposals}/{pk}"

    def decision(self, path, value="accept", client=None, **extra):
        return self.write(path + "/decide", client, decision=value, **extra)

    def stale(self, path):
        self.error(
            self.post(self.owner, path + "/decide", request_id=key(), decision="accept"),
            409,
            "contribution_stale",
        )
        self.decision(path, "reject")

    def blocked(self, sql, params=()):
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)


class ContributionTests(IntegrationCase):
    def test_decision_receipt_precedes_semantic_validation(self):
        path = self.declare()
        request_id = key()
        self.decision(path, request_id=request_id)
        for token, status, code in (
            (request_id, 409, "request_id_conflict"),
            (key(), 400, "invalid_input"),
        ):
            self.error(
                self.post(self.owner, path + "/decide", request_id=token, decision="unknown"),
                status,
                code,
            )

    def test_replacing_same_number_in_another_repository_cannot_change_attribution(self):
        self.decision(self.declare())
        published = Issue.objects.get()
        other = Repository.objects.create(owner=published.repo.owner, name="other")
        ordinary = Issue.objects.create(
            repo=other, number=published.number, author=other.owner, title="Unrelated", body=""
        )
        self.blocked(
            "UPDATE OR REPLACE hosting_issue SET repo_id=%s WHERE id=%s",
            (published.repo_id, ordinary.pk),
        )
        self.assertEqual(Issue.objects.get(repo=published.repo), published)

    def test_held_publication_sponsor_attribution_suppression_and_control(self):
        self.subscribe("pull.opened,issue.opened")
        self.assertEqual(
            self.member.get(self.policy).json(), dict(EXAMPLES["policy"], visibility_version=0)
        )
        path = self.declare()
        self.assertEqual(set(self.member.get(path).json()), set(EXAMPLES["issue"]))
        self.assertEqual(
            set(self.owner.get(self.proposals).json()["items"][0]),
            set(EXAMPLES["contributions"]["items"][0]),
        )
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(Notice.objects.exists())
        self.assertEqual(Activity.objects.count(), 1)
        self.write(self.policy, mode="allow", version="0")
        self.assertFalse(Issue.objects.exists())
        decision = key()
        for _ in range(2):
            self.decision(path, request_id=decision)
            self.assertEqual(self.declare(), path)
        self.assertEqual(Issue.objects.get().author, self.sponsor)
        self.assertEqual(Notice.objects.get().actor, self.sponsor)
        self.assertEqual(Activity.objects.count(), 2)
        self.assertEqual(self.owner.get(path).json()["state"], "accepted")
        self.error(
            self.post(self.owner, path + "/decide", request_id=key(), decision="reject"),
            409,
            "contribution_decided",
        )
        pr = self.declare(dict(self.proposal, version="1"))
        self.assertEqual(self.member.get(pr).json()["number"], 2)
        self.assertEqual(Pull.objects.get(number=2).author, self.sponsor)
        self.assertFalse(Delivery.objects.exists())
        self.open_issue()
        self.write(
            self.pulls, self.member, **dict(self.request, request_id=self.proposal["request_id"])
        )
        self.assertEqual(
            list(Delivery.objects.order_by("pk").values_list("event", "subject_id")),
            [("issue.opened", 2), ("pull.opened", 3)],
        )
        self.assertEqual(Notice.objects.count(), 3)
        self.change_visibility("public")
        for kind, number, tool in (
            ("issues", 1, "formatter"),
            ("issues", 2, None),
            ("pulls", 1, None),
            ("pulls", 2, "formatter"),
        ):
            self.assertEqual(
                self.client.get(f"{self.url}/{kind}/{number}/automation").json(), {"tool": tool}
            )
        self.error(self.client.get(path), 401, "auth_required")
        self.error(self.client.get(self.issues + "/3/automation"), 404, "not_found")
        self.blocked("UPDATE hosting_contribution SET number=2 WHERE kind='issue'")
        self.blocked("DELETE FROM hosting_contribution")
        self.blocked("UPDATE hosting_issue SET author_id=1")
        self.blocked("UPDATE hosting_pull SET author_id=1 WHERE number=2")
        self.blocked(
            "UPDATE hosting_receipt SET response='{}' WHERE endpoint LIKE '%/integrations/%'"
        )

    def test_current_rights_before_lookup_and_replay(self):
        path = self.declare(self.proposal)
        issue = self.declare()
        scoped = bearer(self.post(sign_in("lab"), TOKENS, **issuance("write")).json()["token"])
        read = bearer(self.post(sign_in("alex"), TOKENS, **issuance()).json()["token"])
        for client in (scoped, read):
            self.assertEqual(client.get(self.proposals).json()["items"], [])
            self.error(client.get(path), 404, "not_found")
            self.error(client.get(self.hooks), 403, "forbidden")
            self.error(client.get(self.deliveries + "/999"), 403, "forbidden")
            self.error(
                self.post(
                    client, self.proposals + "/999/decide", request_id=key(), decision="accept"
                ),
                403,
                "forbidden",
            )
        self.error(
            self.post(scoped, path + "/decide", request_id=key(), decision="reject"),
            404,
            "not_found",
        )
        self.error(
            self.post(read, path + "/decide", request_id=key(), decision="reject"), 403, "forbidden"
        )
        withdrawal = key()
        self.decision(path, "reject", self.member, request_id=withdrawal)
        Grant.objects.update(role="reader")
        self.error(self.member.get(path), 404, "not_found")
        self.error(
            self.post(self.member, path + "/decide", request_id=withdrawal, decision="reject"),
            404,
            "not_found",
        )
        self.error(self.post(self.member, self.proposals, **self.proposal), 403, "forbidden")
        self.assertEqual(len(self.member.get(self.proposals).json()["items"]), 1)
        self.decision(issue, "reject", self.member)
        self.assertEqual(self.declare(), issue)
        Grant.objects.all().delete()
        self.error(self.member.get(self.policy), 404, "repository_not_found")
        self.change_visibility("public")
        self.error(self.member.get(self.policy), 403, "forbidden")
        self.error(self.client.get(self.policy), 401, "auth_required")

    def test_logout_survives_recovery_and_revocation_do_not(self):
        session = sign_in("alex")
        path = self.declare(client=session)
        self.assertEqual(self.post(session, "/api/v1/logout").status_code, 200)
        self.decision(path)
        session = sign_in("alex")
        browser_path = self.declare(dict(self.issue, request_id=key()), session)
        token_path = self.declare(self.proposal)
        code = self.post(session, RECOVERY, password=PASSWORD).json()["code"]
        response = self.post(session, RECOVER, username="alex", code=code, password=NEW_PASSWORD)
        self.assertEqual(response.status_code, 200)
        self.stale(browser_path)
        self.stale(token_path)
        self.assertEqual(Issue.objects.count(), 1)
        self.assertEqual(Pull.objects.count(), 1)

    def test_token_scope_change_and_permission_loss(self):
        token = self.post(sign_in("alex"), TOKENS, **issuance("write")).json()
        path = self.declare(self.proposal, bearer(token["token"]))
        Token.objects.filter(pk=token["id"]).update(scope="read")
        self.stale(path)
        path = self.declare(dict(self.proposal, request_id=key()))
        Grant.objects.update(role="reader")
        self.stale(path)
        path = self.declare()
        Grant.objects.all().delete()
        self.stale(path)

    def test_source_drift_rejection_and_replay(self):
        path = self.declare(self.proposal)
        git(self.bare, "update-ref", "refs/heads/fix/http", self.base)
        self.assertEqual(self.declare(self.proposal), path)
        self.stale(path)

        def check(code, status=409, **changes):
            self.error(
                self.post(
                    self.member, self.proposals, **dict(self.proposal, request_id=key(), **changes)
                ),
                status,
                code,
            )

        check("revision_changed")
        check("invalid_input", 400, head_oid=self.base)
        check("ref_not_found", 404, head="missing")
        check("invalid_input", 400, base_oid="x")
        git(self.bare, "update-ref", "refs/heads/fix/http", self.head)
        path = self.declare(dict(self.proposal, request_id=key()))
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        self.stale(path)
        self.assertEqual(Pull.objects.count(), 1)

    def test_rechecks_after_git_and_publication_rollback(self):
        path = self.declare(self.proposal)
        original = reviews.changes

        def revoke(*args):
            Grant.objects.update(role="reader")
            return original(*args)

        with patch.object(reviews, "changes", revoke):
            self.stale(path)
        Grant.objects.update(role="writer")
        path = self.declare()
        with connection.cursor() as cursor:
            cursor.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON hosting_receipt
                BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        self.error(
            self.post(self.owner, path + "/decide", decision="accept", request_id=key()),
            503,
            "service_unavailable",
        )
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(Notice.objects.exists())
        self.assertEqual(self.member.get(path).json()["state"], "pending")
        self.assertEqual(Activity.objects.count(), 1)
        self.assertFalse(Audit.objects.filter(action="Accept contribution").exists())

    def test_policy_visibility_order_limits_and_replay(self):
        path = self.declare()
        change = dict(version="0", mode="decline", request_id=key())
        self.write(self.policy, **change)
        self.write(self.policy, **change)
        self.error(
            self.post(self.owner, self.policy, **dict(change, request_id=key())),
            409,
            "policy_changed",
        )
        self.write(self.policy, version="1", mode="decline")
        self.assertEqual(self.member.get(self.policy).json()["version"], 1)
        self.assertEqual(self.declare(), path)
        self.stale(path)

        def check(status, code, **extra):
            self.error(
                self.post(
                    self.member, self.proposals, **(dict(self.issue, request_id=key()) | extra)
                ),
                status,
                code,
            )

        check(409, "policy_changed")
        check(403, "automation_declined", version="1")
        check(409, "request_id_conflict", request_id=self.issue["request_id"], title="changed")
        self.write(self.policy, version="1", mode="hold")
        held = self.declare(dict(self.issue, version="2", request_id=key()))
        self.change_visibility("public")
        self.change_visibility("private")
        self.stale(held)
        check(409, "visibility_changed")
        for v in ("00", "9" * 19, "-1", "1.0"):
            check(400, "invalid_input", visibility_version=v)
        for _ in range(10):
            self.declare(dict(self.issue, request_id=key(), version="2", visibility_version="2"))
        check(413, "limit_exceeded", version="2", visibility_version="2")
        self.assertEqual(
            len(self.member.get(self.proposals, {"state": "pending"}).json()["items"]), 10
        )
        self.error(self.member.get(self.proposals + "?before=1&before=1"), 400, "invalid_input")
        self.error(self.member.get(self.proposals + "?state=bogus"), 400, "invalid_input")

    def test_held_pull_acceptance_has_its_own_request_identity(self):
        path = self.declare(self.proposal)
        decision = key()
        self.decision(path, request_id=decision)
        row = Pull.objects.get(number=2)
        self.assertNotIn(str(row.request_id), (decision, self.proposal["request_id"]))
        self.assertEqual(row.author, self.sponsor)
        self.assertEqual(self.owner.get(path).json()["number"], 2)
        git(self.bare, "update-ref", "-d", "refs/heads/fix/http")
        self.decision(path, request_id=decision)
        self.assertEqual(Pull.objects.count(), 2)

    def test_repository_pending_limit_and_page_visibility(self):
        from .base import client_for

        for index in range(10):
            account = User.objects.create(username=f"member{index}")
            Grant.objects.create(repo=self.repo_row, user=account, role="reader")
            member = client_for(account.username)
            for _ in range(10):
                self.declare(dict(self.issue, request_id=key()), member)
        self.error(self.post(self.member, self.proposals, **self.issue), 413, "limit_exceeded")
        first = self.owner.get(self.proposals).json()
        self.assertEqual(first["next"], 51)
        last = self.owner.get(self.proposals, {"before": 51, "state": "pending"}).json()
        self.assertEqual(len(last["items"]), 50)
        self.assertIsNone(last["next"])
        self.assertEqual(len(member.get(self.proposals).json()["items"]), 10)

    def test_malformed_input_and_comparison_limits(self):
        for data in (
            dict(self.issue, unknown="x"),
            dict(self.issue, base="main"),
            dict(self.issue, body="x" * 4001),
            dict(self.proposal, body="x" * 16001),
            dict(self.proposal, head="bad ref"),
            dict(self.issue, version=0),
        ):
            self.error(self.post(self.member, self.proposals, **data), 400, "invalid_input")
        self.error(
            self.member.post(
                self.proposals,
                data=json.dumps(self.issue)[:-1] + ',"title":"other"}',
                content_type="application/json",
            ),
            400,
            "invalid_input",
        )
        unrelated = git(
            self.bare, "commit-tree", git(self.bare, "rev-parse", "main^{tree}"), "-m", "root"
        )
        git(self.bare, "update-ref", "refs/heads/other", unrelated)
        self.error(
            self.post(
                self.member, self.proposals, **dict(self.proposal, head="other", head_oid=unrelated)
            ),
            400,
            "invalid_input",
        )
        with patch.object(reviews, "FILE_LIMIT", 0):
            self.error(
                self.post(self.member, self.proposals, **self.proposal), 413, "limit_exceeded"
            )
        path = self.declare(self.proposal)
        with patch.object(reviews, "LIST_LIMIT", 1):
            self.error(
                self.post(self.owner, path + "/decide", decision="accept", request_id=key()),
                413,
                "limit_exceeded",
            )
        self.assertEqual(self.member.get(path).json()["state"], "pending")


class SubscriptionTests(IntegrationCase):
    def test_configuration_bounds_revisions_rotation_and_removal(self):
        from django.conf import settings

        from hosting.destinations import configuration

        confirmation = self.confirmation()
        approval = self.owner.get(self.hooks).json()
        encoded = json.dumps(self.target, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(
            confirmation["revision"],
            hmac.new(
                settings.SECRET_KEY.encode(), b"gp-destination-v1." + encoded, "sha256"
            ).hexdigest(),
        )
        for secret in ("address", "key", "path"):
            self.assertNotIn(self.target[secret], json.dumps(approval))
        session = sign_in()
        hook = self.write(self.hooks, session, **confirmation)["id"]
        self.assertEqual(self.post(session, "/api/v1/logout").status_code, 200)
        self.assertTrue(self.owner.get(self.hooks).json()["items"][0]["active"])
        self.error(
            self.post(self.owner, self.hooks, **dict(confirmation, request_id=key())),
            409,
            "subscription_exists",
        )
        self.error(
            self.post(self.owner, self.hooks, **dict(confirmation, events="bad")),
            409,
            "request_id_conflict",
        )
        for extra in (
            dict(address="127.0.0.1"),
            dict(address="100.64.0.1"),
            dict(address="ff00::1"),
            dict(address="fec0::1"),
            dict(address="::ffff:8.8.8.8"),
            dict(address="::ffff:127.0.0.1"),
            dict(host="Example.org"),
            dict(host="127.0.0.1"),
            dict(host="evil\n"),
            dict(path="/a/../b"),
            dict(path="//events"),
            dict(path="/" + "a" * 256),
            dict(port=443.0),
            dict(generation=True),
            dict(generation=2**31),
            dict(key="a" * 63),
            dict(name="A"),
            dict(other=1),
        ):
            self.configure(dict(self.target, **extra))
            self.assertEqual(configuration(), ("invalid", {}), extra)
        self.configure(self.target, dict(self.target, name="other"))
        self.assertEqual(configuration(), ("invalid", {}))
        self.config.write_text('{"destinations":[],"destinations":[]}')
        self.assertEqual(configuration(), ("invalid", {}))
        self.config.write_bytes(b" " * 65537)
        self.assertEqual(configuration(), ("invalid", {}))
        self.configure(self.target)
        self.config.chmod(0o640)
        self.assertEqual(configuration(), ("invalid", {}))
        self.config.chmod(0o600)
        link = self.root / "link"
        link.symlink_to(self.config)
        for path in (
            link,
            self.root / "bad",
            self.root / "dist" / "bad",
            Path("relative"),
            self.root,
        ):
            if path.name == "bad":
                path.parent.mkdir(exist_ok=True)
                path.touch(mode=0o600)
                path.write_bytes(self.config.read_bytes())
            with patch.dict(os.environ, GIT_PLATFORM_DESTINATIONS=str(path)):
                self.assertEqual(configuration(), ("invalid", {}))
        self.configure(dict(self.target, path="/other"))
        self.assertFalse(self.owner.get(self.hooks).json()["items"][0]["active"])
        self.error(
            self.post(self.owner, self.hooks, **dict(confirmation, request_id=key())),
            409,
            "destination_changed",
        )
        del os.environ["GIT_PLATFORM_DESTINATIONS"]
        self.assertEqual(self.owner.get(self.hooks).json()["configuration"], "absent")
        self.assertEqual(self.write(self.hooks, **confirmation)["id"], hook)
        self.open_issue()
        for _ in range(2):
            self.write(f"{self.hooks}/{hook}/remove")
        self.assertEqual(self.owner.get(self.hooks).json()["items"], [])
        self.assertEqual(Audit.objects.filter(action="Remove subscription").count(), 1)
        self.assertEqual(
            self.owner.get(self.deliveries, {"hook": hook}).json()["items"][0]["status"], "stopped"
        )

    def test_version_replay_and_overflow_order(self):
        second = dict(self.target, name="other", key=secrets.token_hex(32))
        self.configure(self.target, second)
        first = self.subscribe()
        self.open_issue()
        other = self.subscribe("issue.opened", "other")
        with patch.object(events, "QUEUE_LIMIT", 2):
            request_id = key()
            self.open_issue(request_id=request_id)
            self.open_issue(request_id=request_id)
            self.assertEqual(
                list(Delivery.objects.values_list("hook_id", flat=True)), [first, first]
            )
            self.open_issue()
        a, b = self.owner.get(self.hooks).json()["items"]
        self.assertEqual((a["missed"], b["missed"]), (1, 2))
        self.assertIsNotNone(b["last_missed_at"])
        self.assertEqual(b["id"], other)
        self.assertEqual(events.QUEUE_LIMIT, 1000)
        old = self.confirmation()
        self.change_visibility("public")
        self.change_visibility("private")
        self.assertEqual(Delivery.objects.filter(status="stopped").count(), 2)
        self.error(self.post(self.owner, self.hooks, **old), 409, "visibility_changed")
        self.open_issue()
        self.assertEqual(Delivery.objects.count(), 2)
        self.blocked("UPDATE hosting_subscription SET origin='https://other.org'")
        self.blocked("UPDATE hosting_delivery SET status='failed'")

    def test_release_merge_and_run_events(self):
        from hosting import runner

        self.subscribe("pull.merged,release.published,run.completed")
        git(self.bare, "tag", "-a", "v1", self.head, "-m", "release")
        release = dict(
            tag="v1",
            title="release",
            notes="secret",
            visibility="private",
            request_id=key(),
            oid=git(self.bare, "rev-parse", "refs/tags/v1"),
        )
        for _ in range(2):
            self.write(self.url + "/releases", **release)
        pk = self.publish()
        cancelled = self.dispatch(pk)
        self.write(f"{self.runs}/{cancelled}/cancel")
        failed = self.dispatch(pk)
        run = runner.claim(self.repo_row)
        runner.owned(run).update(status="recovery_required", reason="recovery_required")
        self.assertEqual(Delivery.objects.count(), 2)
        self.operate("reconcile_automation")
        success = self.dispatch(pk)
        run = runner.claim(self.repo_row)
        for step in run.steps:
            step.update(status="success", exit_code=0, duration_ms=1)
        runner.finish(run, "success", None)
        merge = self.submit()
        self.assertEqual(
            list(Delivery.objects.order_by("pk").values_list("event", "subject_id", "oid")),
            [
                ("release.published", 1, self.head),
                ("run.completed", cancelled, self.base),
                ("run.completed", failed, self.base),
                ("run.completed", success, self.base),
                ("pull.merged", merge, git(self.bare, "rev-parse", "main")),
            ],
        )

    def test_deferred_completion_cannot_cross_visibility_interval(self):
        run = self.dispatch(self.publish())
        merge = self.submit("queue")
        self.change_visibility("public")
        self.change_visibility("private")
        self.subscribe("run.completed,pull.merged")
        self.write(f"{self.runs}/{run}/cancel")
        self.operate()
        self.assertEqual(self.show(merge)["status"], "merged")
        self.assertFalse(Delivery.objects.exists())
        self.blocked("UPDATE hosting_runaudience SET version=2")
        self.blocked("UPDATE hosting_mergeaudience SET version=2")

    def test_actual_hook_queue_and_page_limits(self):
        targets = [
            dict(self.target, name=f"target-{i:02}", key=secrets.token_hex(32)) for i in range(32)
        ]
        self.configure(*targets, self.target)
        self.assertEqual(self.owner.get(self.hooks).json()["configuration"], "invalid")
        self.configure(*targets)
        for target in targets:
            self.subscribe("issue.opened", target["name"])
        self.configure(self.target)
        self.error(self.post(self.owner, self.hooks, **self.confirmation()), 413, "limit_exceeded")
        for _ in range(32):
            self.open_issue()
        self.assertEqual(Delivery.objects.count(), 1000)
        items = self.owner.get(self.hooks).json()["items"]
        self.assertEqual([h["missed"] for h in items], [0] * 8 + [1] * 24)
        self.assertFalse(any(h["active"] for h in items))
        first = self.owner.get(self.deliveries, {"status": "waiting"}).json()
        self.assertEqual(first["next"], 951)
        self.assertEqual([d["id"] for d in first["items"]], list(range(1000, 950, -1)))
        last = self.owner.get(self.deliveries, {"before": "951", "hook": "1"}).json()
        self.assertIsNone(last["next"])
        self.assertTrue(all(d["hook"] == 1 and d["id"] < 951 for d in last["items"]))

    def test_stale_and_blocked_events_keep_admitted_revision(self):
        from hosting import runner

        self.subscribe("run.completed")
        pk = self.publish()
        stale = self.dispatch(pk)
        blocked = self.dispatch(pk)
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        self.assertEqual(runner.claim(self.repo_row).status, "stale")
        Grant.objects.update(role="reader")
        self.assertEqual(runner.claim(self.repo_row).status, "blocked")
        self.assertEqual(
            list(Delivery.objects.order_by("pk").values_list("subject_id", "oid")),
            [(stale, self.base), (blocked, self.base)],
        )
