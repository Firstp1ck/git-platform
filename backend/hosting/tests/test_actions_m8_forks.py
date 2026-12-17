"""M8c: a fork pull request runs Actions only after a member approves its revision, as an untrusted run."""

import io
import itertools
import json
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings

from hosting.actions import cache_rpc, grants, promotion
from hosting.actions import events as actions_events
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionEvent,
    ActionForkApproval,
    ActionGrant,
    ActionJob,
    ActionRun,
    ProposalRevision,
    Pull,
    Repository,
)

from . import test_actions_m5 as m5
from .base import client_for, git
from .test_actions_m6_access import READER, READER_PATH
from .test_actions_m6_artifact_rpc import ArtifactRpcHelpers, Running
from .test_actions_m6_cache import ARCHIVE, CacheHelpers
from .test_community import CommunityCase
from .test_reviews import key

PATH = ".github/workflows/ci.yml"
WORKFLOW = """name: CI
on:
  pull_request:
  workflow_dispatch:
permissions:
  contents: write
  id-token: write
  pull-requests: write
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ${{ vars.DEPLOY_HOST }}
"""
DEPLOY = """name: CI
on:
  pull_request:
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: production
    steps:
      - run: echo deploy
"""


class ForkCase(ArtifactRpcHelpers, m5.M5Helpers, CommunityCase):
    """A public repository whose outside contributor `alex` opens fork pull request 1; `lab` owns it."""

    workflow = WORKFLOW
    extra_files = {}
    isolated_pool = True

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.repo_row = Repository.objects.get(pk=1)
        self.commit = self.commit_files({PATH: self.workflow, **self.extra_files}, "add ci")
        self.policy = self.approve(PATH)
        fork = self.done(self.member, self.url + "/forks", name="contrib")
        self.copy = self.bare.parent / f"{fork['id']}.git"
        self.source = str(fork["id"])
        self.scopes = (f"m8c-{n}" for n in itertools.count())
        self.approvals = self.detail + "/actions/fork_approvals"
        _pool, self.standard = self.enroll()
        self.isolated = self.enroll_isolated() if self.isolated_pool else None
        self.token = self.isolated

    def done(self, client, path, **data):
        response = self.post(client, path, **{"request_id": key(), **data})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def enroll_isolated(self):
        pool = actions_workers.enroll_pool(
            name="linux-isolated",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=m5.IMAGE_DIGEST,
            enabled=True,
            trust_class="isolated",
            memory_mib=4096,
            scratch_mib=16384,
            max_concurrent_jobs=4,
        )
        return actions_workers.enroll_supervisor(pool, "sup-iso", machine_id="m-durable")[1]

    def tip(self):
        return git(self.bare, "rev-parse", "refs/heads/main")

    def advance(self):
        (self.work / "notes.txt").write_text("fork\n" + key() + "\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "fork change")
        git(self.work, "push", "--force", str(self.copy), "HEAD:refs/heads/main")
        return git(self.work, "rev-parse", "HEAD")

    def fork_fields(self, head, generation):
        return dict(
            source_id=self.source,
            head="main",
            base="main",
            base_oid=self.tip(),
            head_oid=head,
            upstream_name="relay",
            confirm="publish-history",
            visibility_version="1",
            source_visibility_version="0",
            generation=str(generation),
        )

    def open_fork_pull(self):
        head = self.advance()
        self.done(self.member, self.url + "/fork-pulls", **self.fork_fields(head, 0), title="Contribute", body="")
        self.process()
        return head

    def revise(self):
        """Publish another fork revision and return its head."""
        head = self.advance()
        generation = Pull.objects.get(number=1).lifecycle.generation
        self.done(self.member, self.detail + "/fork-revisions", **self.fork_fields(head, generation))
        self.process()
        return head

    def second_fork_pull(self):
        """Open fork pull request 2 from the fork's `other` branch, at generation 1 like the first."""
        if (existing := Pull.objects.filter(number=2).first()) is not None:
            return existing
        git(self.work, "checkout", "-q", "-B", "other")
        (self.work / "other.txt").write_text(key())
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "other change")
        git(self.work, "push", str(self.copy), "HEAD:refs/heads/other")
        fields = self.fork_fields(git(self.work, "rev-parse", "HEAD"), 0) | {"head": "other"}
        self.done(self.member, self.url + "/fork-pulls", **fields, title="Second", body="")
        git(self.work, "checkout", "-q", "-")
        return Pull.objects.get(number=2)

    def process(self):
        with self.captureOnCommitCallbacks(execute=True):
            actions_events.process_events(repo=self.repo_row)

    def approve_revision(self, generation, head, client=None, number=1):
        return self.post(
            client or self.owner,
            f"{self.pulls}/{number}/actions/fork_approvals",
            request_id=key(),
            generation=str(generation),
            head_oid=head,
        )

    def approve_ok(self, generation, head):
        resp = self.approve_revision(generation, head)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.process()
        return resp.json()

    def reasons(self, **filters):
        events = ActionEvent.objects.filter(event_name="pull_request", **filters).order_by("pk")
        return [(ev.diagnostics or [{}])[0].get("reason") for ev in events]

    def claim(self, token, scope=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.poll(token, scope or next(self.scopes))

    def run_all(self, token):
        while (claimed := self.claim(token, scope := next(self.scopes))) is not None:
            with self.captureOnCommitCallbacks(execute=True):
                self.drive(token, claimed, scope)


class ForkApprovalTests(ForkCase):
    def test_a_fork_revision_runs_untrusted_on_an_isolated_pool_only_after_approval(self):
        head = self.open_fork_pull()
        self.assertEqual(self.reasons(origin_op__startswith="proposal:"), ["fork_approval_required"])
        self.assertFalse(ActionRun.objects.exists())
        self.assertEqual(self.owner.get(self.approvals).json(), {"items": []})

        approval = self.approve_ok(1, head)
        self.assertEqual(
            {k: approval[k] for k in ("generation", "head_oid", "approver")},
            {"generation": 1, "head_oid": head, "approver": "lab"},
        )
        self.assertEqual(
            [(i["generation"], i["ref"]) for i in self.owner.get(self.approvals).json()["items"]],
            [(1, "refs/git-platform/proposals/1/1")],
        )
        self.assertEqual([item["id"] for item in self.owner.get(self.approvals).json()["items"]], [approval["id"]])
        # Approvals are a member view; the contributor sees the run, not who approved it.
        self.assertIn(self.member.get(self.approvals).status_code, (403, 404))
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["matched"])
        run = ActionRun.objects.get()
        self.assertTrue(grants.untrusted_run(run))

        # A standard pool never takes it, whatever its labels.
        self.assertIsNone(self.claim(self.standard))
        claimed = self.claim(self.isolated, scope := next(self.scopes))
        plan = claimed["plan"]
        self.assertEqual(plan["event_trust"], grants.UNTRUSTED_FORK)
        self.assertEqual(plan["merge_ref"], "refs/pull/1/merge")
        # The workflow asks for write scopes; the fork ceiling leaves contents read and nothing else.
        self.assertEqual({k: v for k, v in plan["permissions"].items() if v != "none"}, {"contents": "read"})
        self.assertEqual(plan["vars"], {})
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.isolated, claimed, scope)
        self.assertEqual(run.attempts.get().status, "succeeded")
        # It asked for id-token: write too, so its job got no identity token grant.
        self.assertFalse(ActionGrant.objects.filter(job__attempt__run=run, kind="oidc").exists())

        # A rerun keeps the run untrusted and on isolated pools.
        with self.captureOnCommitCallbacks(execute=True):
            rerun = self.owner.post(
                f"{self.actions_url}/runs/{run.pk}/rerun",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(rerun.status_code, 200, rerun.content)
        self.assertIsNone(self.claim(self.standard))
        self.assertEqual(self.claim(self.isolated)["plan"]["event_trust"], grants.UNTRUSTED_FORK)

    def test_a_branch_pull_request_stays_trusted(self):
        head = self.open_fork_pull()
        self.approve_ok(1, head)
        self.run_all(self.isolated)
        self.done(self.owner, self.pulls, base="main", head="fix/http", title="Branch", body="")
        self.process()
        run = ActionRun.objects.order_by("-pk").first()
        self.assertFalse(grants.untrusted_run(run))
        self.assertIsNone(self.claim(self.isolated))
        plan = self.claim(self.standard)["plan"]
        self.assertEqual(plan["event_trust"], "trusted")

    def test_repository_variables_reach_trusted_runs_but_not_fork_runs(self):
        resp = self.owner.post(
            f"{self.actions_url}/variables/deploy_host",
            json.dumps({"request_id": key(), "value": "staging.example.test", "version": "0"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        with self.captureOnCommitCallbacks(execute=True):
            dispatched = self.dispatch(self.policy["id"], client=self.owner)
        self.assertEqual(dispatched.status_code, 200, dispatched.content)
        trusted_run = ActionRun.objects.get()
        self.assertFalse(grants.untrusted_run(trusted_run))
        # A trusted run never lands on an isolated pool.
        self.assertIsNone(self.claim(self.isolated))
        trusted = self.claim(self.standard)
        self.assertNotEqual(trusted["plan"].get("event_trust"), grants.UNTRUSTED_FORK)
        self.assertEqual(trusted["plan"]["vars"], {"DEPLOY_HOST": "staging.example.test"})

        head = self.open_fork_pull()
        self.approve_ok(1, head)
        self.assertEqual(self.claim(self.isolated)["plan"]["vars"], {})

    def test_only_another_member_who_may_push_approves_the_current_revision(self):
        head = self.open_fork_pull()
        self.error(self.approve_revision(1, head, self.member), 403, "forbidden")
        # Push access does not let the author approve their own revision.
        call_command("grant", "lab/relay", "alex", "writer")
        self.error(self.approve_revision(1, head, self.member), 403, "forbidden")
        call_command("revoke", "lab/relay", "alex")
        self.assertIn(self.approve_revision(1, head, self.client).status_code, (401, 403, 404))
        self.error(self.approve_revision(2, head), 409, "revision_changed")
        self.error(self.approve_revision(1, "0" * 40), 409, "revision_changed")
        self.assertEqual(self.approve_revision(0, head).status_code, 400)
        self.assertEqual(self.approve_revision(1, "HEAD").status_code, 400)
        self.assertEqual(self.approve_revision(1, head, number=9).status_code, 404)
        branch = self.done(self.owner, self.pulls, base="main", head="fix/http", title="Branch", body="")
        self.error(self.approve_revision(1, head, number=branch["number"]), 409, "not_a_fork")
        self.done(self.owner, self.detail + "/state", generation="1", state="closed")
        self.error(self.approve_revision(1, head), 409, "pull_closed")
        self.assertFalse(ActionForkApproval.objects.exists())
        self.assertFalse(ActionRun.objects.exists())

    def test_a_new_revision_needs_its_own_approval(self):
        first = self.open_fork_pull()
        resp = self.approve_revision(1, first)
        self.assertEqual(resp.status_code, 200, resp.content)
        second = self.revise()
        # The first approval's event was superseded before it ran.
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["pull_generation_superseded"])
        self.assertEqual(
            self.reasons(origin_op__startswith="proposal:"), ["fork_approval_required", "fork_approval_required"]
        )
        self.assertFalse(ActionRun.objects.exists())
        self.error(self.approve_revision(1, first), 409, "revision_changed")
        self.approve_ok(2, second)
        run = ActionRun.objects.get()
        self.assertTrue(grants.untrusted_run(run))
        self.assertEqual(self.claim(self.isolated)["plan"]["event_trust"], grants.UNTRUSTED_FORK)

    def test_an_approval_survives_a_moving_base_and_a_reopened_pull_request(self):
        head = self.open_fork_pull()
        # Reopening raises the pull request's generation without a new revision.
        self.done(self.owner, self.detail + "/state", generation="1", state="closed")
        self.done(self.owner, self.detail + "/state", generation="1", state="open")
        self.assertEqual(Pull.objects.get(number=1).lifecycle.generation, 2)
        # The approver names the generation the pull request shows, not the revision's.
        self.assertEqual(self.owner.get(self.detail).json()["fork"]["generation"], 2)
        self.error(self.approve_revision(1, head), 409, "revision_changed")
        resp = self.approve_revision(2, head)
        self.assertEqual(resp.status_code, 200, resp.content)
        # The base moves after the fork published the revision: the run tests the approved head
        # merged into the current base.
        git(self.work, "checkout", "-q", "-B", "base", "origin/main")
        base = self.commit_files({"other.txt": "base moved\n"}, "base moves")
        self.process()
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["matched"])
        claimed = self.claim(self.isolated)
        self.assertEqual(claimed["plan"]["event_trust"], grants.UNTRUSTED_FORK)
        merge = claimed["plan"]["source_commit"]
        self.assertEqual(git(self.bare, "rev-list", "--parents", "-n", "1", merge).split()[1:], [base, head])

    def test_other_pull_request_events_of_a_fork_stay_held(self):
        head = self.open_fork_pull()
        approval = self.approve_ok(1, head)
        # Only the `fork_approval:` origin names an approval, even when another origin ends in its id.
        revision = ProposalRevision.objects.get(pull__number=1)
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            actions_events.capture_sql_event(
                self.repo_row,
                "pull_request",
                "synchronize",
                f"m8c:{approval['id']}",
                actor=Pull.objects.get(number=1).author,
                ref="refs/heads/main",
                pull_number=1,
                pull_generation=1,
                base_oid=revision.base_oid,
                head_oid=revision.head_oid,
                payload={"number": 1, "external": True},
                force_capture=True,
            )
        self.process()
        self.assertEqual(self.reasons(origin_op__startswith="m8c:"), ["fork_approval_required"])
        self.done(self.owner, self.detail + "/state", generation="1", state="closed")
        self.process()
        self.assertEqual(self.reasons(action="closed"), ["fork_event_held"])
        self.assertEqual(ActionRun.objects.count(), 1)

    def test_a_required_job_counts_an_approved_fork_run(self):
        self.done(
            self.owner,
            self.url + "/merge-policy",
            branch="main",
            version="0",
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )
        required = self.actions_url + "/required_jobs"
        version = self.owner.get(required, {"branch": "main"}).json()["version"]
        self.done(self.owner, required, branch="main", version=str(version), jobs=f"{PATH}:test", queue="false")
        head = self.open_fork_pull()
        items = self.owner.get(self.detail + "/required_jobs").json()["items"]
        self.assertEqual([(i["job"], i["status"]) for i in items], [("test", "missing")])
        self.approve_ok(1, head)
        self.run_all(self.isolated)
        items = self.owner.get(self.detail + "/required_jobs").json()["items"]
        self.assertEqual([(i["job"], i["status"]) for i in items], [("test", "success")])


    def test_a_writer_approval_acts_as_that_writer_and_reruns_need_their_access(self):
        with patch("sys.stdin", io.StringIO("local-test\n")):
            call_command("create_user", "sam", "--password-stdin")
        call_command("grant", "lab/relay", "sam", "writer")
        head = self.open_fork_pull()
        resp = self.approve_revision(1, head, client=client_for("sam"))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.process()
        attempt = ActionRun.objects.get().attempts.get()
        self.assertEqual((attempt.actor.username, attempt.event_actor.username), ("lab", "sam"))
        claimed = self.claim(self.isolated, scope := next(self.scopes))
        self.assertEqual(claimed["plan"]["github"]["actor"], "sam")
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.isolated, claimed, scope)

        call_command("revoke", "lab/relay", "sam")
        rerun = self.post(self.owner, f"{self.actions_url}/runs/{attempt.run_id}/rerun", request_id=key())
        self.assertEqual((rerun.status_code, rerun.json()["code"]), (409, "actions_rerun_actor_unauthorized"))
        call_command("grant", "lab/relay", "sam", "writer")
        with self.captureOnCommitCallbacks(execute=True):
            rerun = self.post(self.owner, f"{self.actions_url}/runs/{attempt.run_id}/rerun", request_id=key())
        self.assertEqual(rerun.status_code, 200, rerun.content)
        again = ActionRun.objects.get().attempts.order_by("-attempt_number").first()
        self.assertEqual((again.attempt_number, again.actor.username, again.event_actor.username), (2, "lab", "sam"))


class NoIsolatedPoolTests(ForkCase):
    isolated_pool = False

    def test_without_an_isolated_pool_an_approved_run_is_never_claimed(self):
        head = self.open_fork_pull()
        self.approve_ok(1, head)
        self.assertIsNone(self.claim(self.standard))
        # As for any event run no pool can take, the attempt is recorded but never planned.
        attempt = ActionRun.objects.get().attempts.get()
        self.assertEqual((attempt.status, attempt.reason), ("pending", "execution_disabled_m1"))
        self.assertFalse(ActionJob.objects.exists())


class ForkGuardTests(ForkCase):
    def refused(self, guard, write):
        with self.subTest(guard=guard), self.assertRaisesMessage(IntegrityError, guard), transaction.atomic():
            write()

    def sql(self, statement, params=()):
        with connection.cursor() as c:
            c.execute(statement, params)

    def test_sql_ties_each_approval_to_the_current_revision(self):
        first = self.open_fork_pull()
        self.approve_ok(1, first)
        row = ActionForkApproval.objects.get()
        pull = Pull.objects.get(number=1)
        revision = ProposalRevision.objects.get(pull=pull, generation=1)
        owner_id, author_id = row.approver_id, pull.author_id
        insert = (
            "INSERT INTO hosting_actionforkapproval (id, repo_id, pull_id, revision_id, approver_id, created_at)"
            " VALUES (%s, %s, %s, %s, %s, '2026-01-01')"
        )
        guard = "fork_approval_insert"
        self.refused(guard, lambda: self.sql(insert, (None, 1, pull.pk, revision.pk, author_id)))
        self.refused(guard, lambda: self.sql("REPLACE" + insert[6:], (row.pk, 1, pull.pk, revision.pk, owner_id)))
        # Another fork pull request at the same generation cannot borrow this revision.
        other = self.second_fork_pull()
        self.refused(guard, lambda: self.sql(insert, (None, 1, other.pk, revision.pk, owner_id)))
        # A revision still being published is not approvable. Revisions are normally published
        # complete, so the test lifts that guard to store one, then rolls everything back.
        with transaction.atomic():
            (trigger,) = connection.cursor().execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='new_proposal'"
            ).fetchone()
            self.sql("DROP TRIGGER new_proposal")
            pending = ProposalRevision.objects.create(
                repo=revision.repo,
                pull=pull,
                fork=revision.fork,
                branch=revision.branch,
                generation=2,
                ref="refs/git-platform/proposals/1/2",
                base_oid=revision.base_oid,
                head_oid=revision.head_oid,
                size=1,
                sha256="0" * 64,
                pack=b"x",
            )
            self.refused(guard, lambda: self.sql(insert, (None, 1, pull.pk, pending.pk, owner_id)))
            self.sql(trigger)
            transaction.set_rollback(True)
        self.assertFalse(ProposalRevision.objects.filter(generation=2).exists())
        self.refused("fork_approval_immutable", lambda: self.sql("UPDATE hosting_actionforkapproval SET approver_id=approver_id"))
        self.refused("fork_approval_keep", lambda: self.sql("DELETE FROM hosting_actionforkapproval"))

        # A later revision makes the first one stale; the newer one accepts an approval.
        self.revise()
        self.refused(guard, lambda: self.sql(insert, (None, 1, pull.pk, revision.pk, owner_id)))
        newer = ProposalRevision.objects.get(pull=pull, generation=2)
        self.sql(insert, (None, 1, pull.pk, newer.pk, owner_id))
        self.assertEqual(ActionForkApproval.objects.count(), 2)

    def test_sql_ties_each_approval_to_one_matching_event(self):
        head = self.open_fork_pull()
        approval = self.approve_ok(1, head)
        event = ActionEvent.objects.get(origin_op=f"fork_approval:{approval['id']}")
        fields = {f.attname: getattr(event, f.attname) for f in ActionEvent._meta.concrete_fields if f.name != "id"}
        guard = "action_event_fork_approval"
        self.refused(guard, lambda: ActionEvent.objects.create(**{**fields, "occurrence": 1}))
        # A second approval without its event yet: every field must match it.
        pull = Pull.objects.get(number=1)
        self.sql(
            "INSERT INTO hosting_actionforkapproval (repo_id, pull_id, revision_id, approver_id, created_at)"
            " SELECT repo_id, pull_id, revision_id, approver_id, created_at FROM hosting_actionforkapproval"
        )
        second = ActionForkApproval.objects.latest("pk").pk
        fields["origin_op"] = f"fork_approval:{second}"
        for change in (
            {"origin_op": f"fork_approval:{second + 1}"},
            {"event_name": "push"},
            {"pull_number": self.second_fork_pull().number},
            {"pull_generation": pull.lifecycle.generation + 1},
            {"base_oid": "1" * 40},
            {"head_oid": "2" * 40},
        ):
            with self.subTest(change=change):
                self.refused(guard, lambda change=change: ActionEvent.objects.create(**{**fields, **change}))
        ActionEvent.objects.create(**fields)
        self.refused(guard, lambda: ActionEvent.objects.create(**{**fields, "occurrence": 1}))
        # Another origin is unaffected by the guard.
        ActionEvent.objects.create(**{**fields, "origin_op": "m8c:other"})


    def test_an_existing_event_cannot_be_replaced(self):
        head = self.open_fork_pull()
        approved = self.approve_ok(1, head)
        run = ActionRun.objects.get()
        event = ActionEvent.objects.get(origin_op=f"fork_approval:{approved['id']}")
        fields = ActionEvent._meta.concrete_fields
        sql = "INSERT OR REPLACE INTO hosting_actionevent ({}) VALUES ({})".format(
            ",".join(f.column for f in fields), ",".join(["%s"] * len(fields))
        )
        # Same id with an ordinary origin, then a new id with the same occurrence key.
        for changes in ({"origin_op": "push:replaced"}, {"id": event.pk + 100, "action": "edited"}):
            row = ActionEvent.objects.get(pk=event.pk)
            for name, value in changes.items():
                setattr(row, name, value)
            values = [f.get_db_prep_save(getattr(row, f.attname), connection) for f in fields]
            with self.subTest(changes=changes), self.assertRaisesMessage(IntegrityError, "action_event_insert"):
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(sql, values)
        self.assertEqual(ActionEvent.objects.get(pk=event.pk).origin_op, event.origin_op)
        self.assertTrue(grants.untrusted_run(run))
        self.assertEqual(promotion._eligible_ids(run, self.repo_row), set())


class ForkEnvironmentTests(ForkCase):
    workflow = DEPLOY

    def test_a_fork_job_that_names_an_environment_fails_without_a_gate(self):
        body = {"reviewers": "", "wait_timer": "0", "branch_policy": "all", "patterns": ""}
        resp = self.owner.post(
            f"{self.actions_url}/environments/production",
            json.dumps({"request_id": key(), "version": "0", **body}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        head = self.open_fork_pull()
        self.approve_ok(1, head)
        job = ActionJob.objects.get(job_id="deploy")
        self.assertEqual((job.status, job.reason), ("failed", "environment_fork_refused"))
        self.assertIsNone(self.claim(self.isolated))


class ForkArtifactTests(ForkCase):
    extra_files = {READER_PATH: READER}

    def test_fork_artifacts_are_neither_read_by_other_runs_nor_promoted(self):
        head = self.open_fork_pull()
        self.approve_ok(1, head)
        fork_run = ActionRun.objects.get()
        self.token = self.isolated
        build = Running(self, next(self.scopes))
        _, made = self.upload(build, "dist")
        build.finish()
        self.assertEqual(fork_run.attempts.get().status, "succeeded")
        listed = self.owner.get(f"{self.actions_url}/runs/{fork_run.pk}/artifacts").json()["items"]
        self.assertEqual([(i["name"], i["promotable"]) for i in listed], [("dist", False)])
        content = f"{self.actions_url}/runs/{fork_run.pk}/artifacts/{made['artifact_id']}/content"
        self.error(self.owner.get(content), 409, "artifact_not_downloadable")

        reader_policy = self.approve(READER_PATH)
        with self.captureOnCommitCallbacks(execute=True):
            dispatched = self.dispatch(reader_policy["id"], client=self.owner)
        self.assertEqual(dispatched.status_code, 200, dispatched.content)
        self.token = self.standard
        readers = {r.job.job_id: r for r in (Running(self, next(self.scopes)) for _ in range(2))}
        api = "/_actions/api/v3/repos/lab/relay"
        for path in (f"/actions/runs/{fork_run.pk}/artifacts", f"/actions/artifacts/{made['artifact_id']}/zip"):
            refused = self.client.get(api + path, HTTP_AUTHORIZATION=f"Bearer {readers['fetch'].github_token}")
            self.assertEqual((refused.status_code, refused.json()["code"]), (403, "artifact_untrusted_producer"))


class ForkCacheTests(CacheHelpers, ForkCase):
    workflow = WORKFLOW.replace("  workflow_dispatch:", "  push:\n  workflow_dispatch:")

    def test_fork_runs_use_only_their_own_merge_ref_cache(self):
        with transaction.atomic():
            actions_events.capture_sql_event(
                self.repo_row, "push", "updated", "m8c:trusted-push", actor=self.repo_row.owner,
                ref="refs/heads/main", before_oid=self.commit, after_oid=self.commit,
                peeled_commit=self.commit, payload={"origin": "pull_merge"}, force_capture=True,
            )
        self.process()
        self.token = self.standard
        trusted = Running(self, next(self.scopes))
        self.assertEqual(self.save(trusted, "deps").scope, "refs/heads/main")
        trusted.finish()

        head = self.open_fork_pull()
        self.approve_ok(1, head)
        self.token = self.isolated
        fork = Running(self, next(self.scopes))
        merge = "refs/pull/1/merge"
        self.assertEqual(cache_rpc.scopes(fork.job), ([merge], merge))
        self.assertEqual(self.restore(fork, "deps"), {"ok": False, "signed_download_url": "", "matched_key": ""})
        self.assertEqual(self.save(fork, "deps", body=ARCHIVE[::-1]).scope, merge)
        hit = self.restore(fork, "deps")
        self.assertTrue(hit["ok"], hit)
        self.assertEqual(self.content(self.transfer("get", hit["signed_download_url"])), ARCHIVE[::-1])
