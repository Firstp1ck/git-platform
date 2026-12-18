"""M3 Actions tests: Git pre/post-receive capture, SQL lifecycle events, filters, diffs, cron, fairness, and SQL guards."""

import io
import json
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from hosting import receives
from hosting.actions import events as actions_events
from hosting.actions import sources as actions_sources
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionAttempt,
    ActionEvent,
    ActionEventCursor,
    ActionJob,
    ActionPendingReceive,
    ActionRun,
    ActionScheduleEntry,
    ActionScheduleRun,
    ActionSourcePin,
    Pull,
)
from hosting.publication import locked

from .base import git
from .test_landing import LandingCase
from .test_reviews import key

IMAGE_DIGEST = "sha256:" + ("b" * 64)

PUSH_FILTER_WORKFLOW = """name: Push Filter CI
on:
  push:
    branches:
      - main
      - 'release/**'
      - '!release/beta-*'
    paths:
      - 'src/**'
      - '!src/docs/**'
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Hello
        run: echo hello
"""

TAG_AND_PR_WORKFLOW = """name: Tag and PR CI
on:
  push:
    tags:
      - 'v*'
    paths:
      - 'only-ignored-for-tags/**'
  pull_request:
    branches:
      - main
    paths:
      - 'src/**'
  issues:
    types: [opened, closed]
  issue_comment:
    types: [created]
  pull_request_review:
    types: [submitted]
  release:
    types: [published]
  discussion:
    types: [created]
  discussion_comment:
    types: [created]
  repository_dispatch:
    types: [deploy-ping]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - name: Run
        run: echo ok
"""

SCHEDULE_WORKFLOW = """name: Scheduled CI
on:
  schedule:
    - cron: '*/15 * * * *'
    - cron: '30 2 * * *'
      timezone: 'Europe/Berlin'
jobs:
  tick:
    runs-on: ubuntu-latest
    steps:
      - name: Tick
        run: echo tick
"""

TOO_FAST_SCHEDULE_WORKFLOW = """name: Too Fast Cron
on:
  schedule:
    - cron: '*/2 * * * *'
jobs:
  tick:
    runs-on: ubuntu-latest
    steps:
      - name: Tick
        run: echo fast
"""

CONFLICTING_FILTER_WORKFLOW = """name: Conflicting Filter
on:
  push:
    branches: [main]
    branches-ignore: [dev]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Run
        run: echo bad
"""


class ActionsM3Tests(LandingCase):
    def setUp(self):
        super().setUp()
        self.owner_user = User.objects.get(username="lab")
        self.member_user = User.objects.get(username="alex")
        self.actions_url = self.url + "/actions"
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.work_dir, "clone", str(self.bare), "work")
        self.work = self.work_dir / "work"
        git(self.work, "config", "user.name", "Owner")
        git(self.work, "config", "user.email", "owner@example.test")

    def commit_files(self, files, message="commit", branch="main"):
        for rel, content in files.items():
            target = self.work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", message)
        git(self.work, "push", "origin", f"HEAD:refs/heads/{branch}")
        return git(self.work, "rev-parse", "HEAD").strip()

    def approve(self, path, ref="main", version=0):
        resp = self.owner.post(
            self.actions_url + "/approve",
            json.dumps({"path": path, "ref": ref, "version": str(version), "request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def simulate_receive(self, mutate_fn, *, actor=None, accept_gap=False):
        """Exercise the exact pre-receive capture -> Git mutation -> post-receive reconcile protocol."""
        with locked(self.repo_row) as work:
            captured = actions_events.begin_receive(
                self.repo_row, actor=actor or self.owner_user, origin="http_receive"
            )
            with transaction.atomic():
                actions_events.persist_pending_receive(self.repo_row, captured)
            mutate_fn()
            return receives.reconcile(work, accept_gap=accept_gap)

    def test_ordered_globs_and_filter_matrix(self):
        # Ordered positive and ! negative globs (last match wins)
        self.assertTrue(actions_events.match_ordered_globs("release/v1.0", ["release/**", "!release/beta-*"]))
        self.assertFalse(actions_events.match_ordered_globs("release/beta-1", ["release/**", "!release/beta-*"]))
        self.assertTrue(
            actions_events.match_ordered_globs(
                "release/beta-hotfix", ["release/**", "!release/beta-*", "release/beta-hotfix"]
            )
        )
        # Ignore mode
        self.assertFalse(actions_events.match_ordered_globs("docs/readme.md", ["docs/**"], ignore_mode=True))
        self.assertTrue(
            actions_events.match_ordered_globs("docs/api.md", ["docs/**", "!docs/api.md"], ignore_mode=True)
        )

        # Tag pushes ignore path filters and branch-only filters
        ok_tag, reason_tag = actions_events.evaluate_trigger_filters(
            "push", "created", "refs/tags/v1.2.3", [], {"tags": ["v*"], "paths": ["src/**"]}
        )
        self.assertTrue(ok_tag, reason_tag)
        self.assertEqual(reason_tag, "matched_tag_push")

        ok_tag_on_branch_only, reason_bo = actions_events.evaluate_trigger_filters(
            "push", "created", "refs/tags/v1.2.3", ["src/a.py"], {"branches": ["main"]}
        )
        self.assertFalse(ok_tag_on_branch_only)
        self.assertEqual(reason_bo, "tag_excluded_by_branch_only_filter")

        # Run-on-timeout matches path filters; source_unavailable does NOT
        ok_to, r_to = actions_events.evaluate_trigger_filters(
            "push",
            "updated",
            "refs/heads/main",
            [],
            {"branches": ["main"], "paths": ["src/**"]},
            diff_info={"run_on_timeout": True, "unavailable": False, "reason": "file_limit_exceeded"},
        )
        self.assertTrue(ok_to, r_to)
        ok_unav, r_unav = actions_events.evaluate_trigger_filters(
            "push",
            "updated",
            "refs/heads/main",
            [],
            {"branches": ["main"], "paths": ["src/**"]},
            diff_info={"run_on_timeout": False, "unavailable": True, "reason": "source_object_unavailable"},
        )
        self.assertFalse(ok_unav)
        self.assertIn("source_unavailable", r_unav)

        # pull_request_target is held until M8
        ok_prt, r_prt = actions_events.evaluate_trigger_filters(
            "pull_request_target", "opened", "refs/heads/main", ["src/a.py"], {}
        )
        self.assertFalse(ok_prt)
        self.assertEqual(r_prt, "held_until_m8")

    def test_git_receive_capture_rapid_pushes_tags_force_delete_and_gaps(self):
        c1 = self.commit_files(
            {
                ".github/workflows/push.yml": PUSH_FILTER_WORKFLOW,
                ".github/workflows/tagpr.yml": TAG_AND_PR_WORKFLOW,
                "src/app.txt": "v1\n",
            },
            "init workflows",
        )
        self.approve(".github/workflows/push.yml", c1)
        self.approve(".github/workflows/tagpr.yml", c1)

        # Conflicting filter combination is rejected by preview validation
        c_bad = self.commit_files(
            {".github/workflows/bad-filter.yml": CONFLICTING_FILTER_WORKFLOW}, "add conflicting"
        )
        v_bad = self.owner.post(
            self.actions_url + "/validate",
            json.dumps({"path": ".github/workflows/bad-filter.yml", "ref": c_bad}),
            content_type="application/json",
        )
        self.assertEqual(v_bad.status_code, 200)
        self.assertEqual(v_bad.json()["status"], "invalid")

        # 1. Two rapid pushes before any event processing: BOTH exact pushes captured and pinned privately
        oids = []
        for idx, rel in enumerate(("src/docs/note.md", "src/code.py"), start=1):
            def _push_one(rel=rel, idx=idx):
                oids.append(self.commit_files({rel: f"change {idx}\n"}, f"push {idx}"))

            self.simulate_receive(_push_one)

        push_events = list(ActionEvent.objects.filter(repo=self.repo_row, event_name="push").order_by("id"))
        self.assertEqual(len(push_events), 2)
        self.assertEqual(push_events[0].peeled_commit, oids[0])
        self.assertEqual(push_events[1].peeled_commit, oids[1])
        # Both commits are pinned privately under refs/git-platform/actions/pins/
        self.assertTrue(ActionSourcePin.objects.filter(repo=self.repo_row, commit_oid=oids[0]).exists())
        self.assertTrue(ActionSourcePin.objects.filter(repo=self.repo_row, commit_oid=oids[1]).exists())

        # Process both rapid pushes: first touched only src/docs/** (filtered out!), second touched src/code.py (matched!)
        summary = actions_events.process_events(repo=self.repo_row)
        self.assertEqual(summary["events_processed"], 2)
        push_events[0].refresh_from_db()
        push_events[1].refresh_from_db()
        d0 = {d["path"]: d for d in push_events[0].diagnostics}
        d1 = {d["path"]: d for d in push_events[1].diagnostics}
        self.assertFalse(d0[".github/workflows/push.yml"]["matched"])
        self.assertEqual(d0[".github/workflows/push.yml"]["reason"], "paths_filtered")
        self.assertTrue(d1[".github/workflows/push.yml"]["matched"])
        self.assertEqual(ActionRun.objects.filter(repo=self.repo_row, event_name="push").count(), 1)

        # 2. Annotated tag push (peels to commit, bypasses path filter) + non-commit tag rejected
        def _push_tags():
            git(self.work, "tag", "-a", "v1.0.0", "-m", "release v1")
            tmp_blob = self.work_dir / "blob.txt"
            tmp_blob.write_text("not-a-commit\n", encoding="utf-8")
            blob_oid = git(self.work, "hash-object", "-w", str(tmp_blob)).strip()
            git(self.work, "tag", "blob-tag", blob_oid)
            git(self.work, "push", "origin", "refs/tags/v1.0.0", "refs/tags/blob-tag")

        self.simulate_receive(_push_tags)
        tag_push = ActionEvent.objects.get(repo=self.repo_row, event_name="push", ref="refs/tags/v1.0.0")
        self.assertNotEqual(tag_push.after_oid, tag_push.peeled_commit)
        self.assertEqual(tag_push.peeled_commit, oids[1])
        blob_push = ActionEvent.objects.get(repo=self.repo_row, event_name="push", ref="refs/tags/blob-tag")
        self.assertTrue(blob_push.payload.get("non_commit"))
        self.assertEqual(blob_push.peeled_commit, "")

        actions_events.process_events(repo=self.repo_row)
        tag_push.refresh_from_db()
        blob_push.refresh_from_db()
        td = {d["path"]: d for d in tag_push.diagnostics}
        self.assertTrue(td[".github/workflows/tagpr.yml"]["matched"])
        self.assertEqual(td[".github/workflows/tagpr.yml"]["reason"], "matched_tag_push")
        self.assertEqual(blob_push.diagnostics[0]["reason"], "non_commit_ref_rejected")

        # 3. Branch create, force update, delete, and recreate
        def _create_branch():
            git(self.work, "checkout", "-b", "release/v2")
            self.commit_files({"src/rel.py": "rel\n"}, "rel commit", branch="release/v2")

        self.simulate_receive(_create_branch)
        self.assertTrue(
            ActionEvent.objects.filter(repo=self.repo_row, event_name="create", ref="refs/heads/release/v2").exists()
        )

        def _force_push():
            git(self.work, "commit", "--amend", "-m", "amended rel commit")
            git(self.work, "push", "--force", "origin", "HEAD:refs/heads/release/v2")

        self.simulate_receive(_force_push)
        force_ev = ActionEvent.objects.filter(
            repo=self.repo_row, event_name="push", ref="refs/heads/release/v2"
        ).order_by("-id").first()
        self.assertTrue(force_ev.forced)

        def _delete_branch():
            git(self.work, "push", "origin", ":refs/heads/release/v2")

        self.simulate_receive(_delete_branch)
        del_ev = ActionEvent.objects.get(repo=self.repo_row, event_name="delete", ref="refs/heads/release/v2")
        self.assertEqual(del_ev.action, "branch")
        actions_events.process_events(repo=self.repo_row)

        # 4. Pre-receive capture failure refuses mutation on enabled repository
        with patch("hosting.actions.sources.capture_refs", side_effect=OSError("git capture failed")):
            with self.assertRaises(Exception) as ctx:
                actions_events.begin_receive(self.repo_row, actor=self.owner_user)
            self.assertEqual(getattr(ctx.exception, "code", ""), "actions_event_capture_unavailable")

        # 5. Post-receive failure with accept_gap records explicit discovery_gap (never fabricates a push!)
        ActionPendingReceive.objects.create(
            repo=self.repo_row,
            operation_id="gap-op-1",
            origin="http_receive",
            actor=self.owner_user,
            ref_baseline=None,
        )
        with locked(self.repo_row) as work:
            receives.reconcile(work, accept_gap=True)
        gap_ev = ActionEvent.objects.get(repo=self.repo_row, is_gap=True)
        self.assertEqual(gap_ev.event_name, "discovery_gap")
        self.assertEqual(gap_ev.status, "gap")
        self.assertTrue(ActionEventCursor.objects.get(repo=self.repo_row).unresolved_gap)

        # Subsequent pending event is blocked while unresolved_gap is True
        extra = actions_events.capture_sql_event(
            self.repo_row, "issues", "opened", "after-gap-1", actor=self.owner_user
        )
        res_gap = actions_events.process_events(repo=self.repo_row)
        self.assertEqual(res_gap["events_blocked_gap"], 1)
        extra.refresh_from_db()
        self.assertEqual(extra.status, "pending")

        # Direct SQLite triggers reject DELETE and immutable field tampering on ActionEvent / ActionSourcePin
        pin = ActionSourcePin.objects.filter(repo=self.repo_row).first()
        for sql, params in (
            ("DELETE FROM hosting_actionevent WHERE id=?", (tag_push.pk,)),
            ("UPDATE hosting_actionevent SET event_name='delete' WHERE id=?", (tag_push.pk,)),
            ("DELETE FROM hosting_actionsourcepin WHERE id=?", (pin.pk,)),
        ):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql, params)

    def test_pr_test_merge_conflict_sql_events_recursion_fairness_and_backpressure(self):
        c1 = self.commit_files(
            {
                ".github/workflows/tagpr.yml": TAG_AND_PR_WORKFLOW,
                "src/main.txt": "base\n",
            },
            "base commit",
        )
        self.approve(".github/workflows/tagpr.yml", c1)

        # Create clean PR branch touching src/
        git(self.work, "checkout", "-b", "feat-pr")
        head_oid = self.commit_files({"src/main.txt": "base\nfeature\n"}, "feat change", branch="feat-pr")
        git(self.work, "checkout", "main")

        # Open PR via real API -> captures pull_request opened event inside SQL transaction
        pr_resp = self.member.post(
            self.url + "/pulls",
            json.dumps(
                {
                    "title": "Feature PR",
                    "body": "adds feature",
                    "base": "main",
                    "head": "feat-pr",
                    "request_id": key(),
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(pr_resp.status_code, 200, pr_resp.content)
        pr_num = pr_resp.json()["number"]

        pr_ev = ActionEvent.objects.get(
            repo=self.repo_row, event_name="pull_request", action="opened", pull_number=pr_num
        )
        # Process PR event -> builds isolated test merge M, pins refs/pull/<N>/merge, admits run!
        actions_events.process_events(repo=self.repo_row)
        pr_ev.refresh_from_db()
        self.assertEqual(pr_ev.status, "processed")
        self.assertTrue(pr_ev.diagnostics[0]["matched"], pr_ev.diagnostics)
        pr_pin = ActionSourcePin.objects.get(repo=self.repo_row, event=pr_ev, ref=f"refs/pull/{pr_num}/merge")
        self.assertEqual(pr_pin.base_oid, c1)
        self.assertEqual(pr_pin.head_oid, head_oid)
        self.assertNotEqual(pr_pin.commit_oid, head_oid)

        # Conflicting PR produces merge_conflict diagnostic and NO runnable check
        self.commit_files({"src/main.txt": "conflicting-main\n"}, "main conflict")
        conflict_ev = actions_events.capture_sql_event(
            self.repo_row,
            "pull_request",
            "synchronize",
            "pull:conflict:sync",
            actor=self.member_user,
            ref="refs/heads/main",
            pull_number=pr_num,
            pull_generation=1,
        )
        actions_events.process_events(repo=self.repo_row)
        conflict_ev.refresh_from_db()
        self.assertEqual(conflict_ev.diagnostics[0]["reason"], "merge_conflict")

        # SQL-native issue, comment, repository_dispatch (with receipt replay)
        iss = self.member.post(
            self.url + "/issues",
            json.dumps({"title": "Bug", "body": "desc", "request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(iss.status_code, 200)
        iss_num = iss.json()["number"]
        self.assertEqual(
            self.member.post(
                f"{self.url}/issues/{iss_num}/comments",
                json.dumps({"body": "commenting", "request_id": key()}),
                content_type="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.member.post(
                f"{self.url}/issues/{iss_num}/state",
                json.dumps({"state": "closed", "request_id": key()}),
                content_type="application/json",
            ).status_code,
            200,
        )
        rid = key()
        d1 = self.member.post(
            self.actions_url + "/dispatches",
            json.dumps({"request_id": rid, "event_type": "deploy-ping", "client_payload": {"env": "qa"}}),
            content_type="application/json",
        )
        self.assertEqual(d1.status_code, 200, d1.content)
        d2 = self.member.post(
            self.actions_url + "/dispatches",
            json.dumps({"request_id": rid, "event_type": "deploy-ping", "client_payload": {"env": "qa"}}),
            content_type="application/json",
        )
        self.assertEqual(d2.status_code, 200)
        self.assertEqual(d1.json()["id"], d2.json()["id"])

        # Events endpoint returns captured events
        ev_list = self.member.get(self.actions_url + "/events")
        self.assertEqual(ev_list.status_code, 200)
        names = {(e["event_name"], e["action"]) for e in ev_list.json()["items"]}
        self.assertIn(("issues", "opened"), names)
        self.assertIn(("issues", "closed"), names)
        self.assertIn(("issue_comment", "created"), names)
        self.assertIn(("repository_dispatch", "deploy-ping"), names)

        # Recursion suppression: unknown origin or depth-2 workflow_run -> suppressed; depth-1 push -> workflow_run allowed
        rec_ev = actions_events.capture_sql_event(
            self.repo_row,
            "workflow_run",
            "completed",
            "recursive-test-1",
            actor=self.owner_user,
            origin_run_id=999,
        )
        self.assertEqual(rec_ev.status, "suppressed")
        orig_pr_run = ActionRun.objects.filter(repo=self.repo_row, event_name="pull_request").first()
        self.assertIsNotNone(orig_pr_run)
        chain_ev = actions_events.capture_sql_event(
            self.repo_row,
            "workflow_run",
            "completed",
            "chain-depth1-test",
            actor=self.owner_user,
            origin_run_id=orig_pr_run.pk,
        )
        self.assertEqual(chain_ev.status, "pending")
        # Push from origin_run_id is suppressed
        rec_push = actions_events.capture_sql_event(
            self.repo_row,
            "push",
            "updated",
            "recursive-push-1",
            actor=self.owner_user,
            origin_run_id=orig_pr_run.pk,
        )
        self.assertEqual(rec_push.status, "suppressed")

        # Pushing to an open same-repo PR head branch emits pull_request synchronize
        def _push_pr_head():
            git(self.work, "checkout", "feat-pr")
            self.commit_files({"src/extra.txt": "second pr commit\n"}, "pr sync commit", branch="feat-pr")
            git(self.work, "checkout", "main")

        self.simulate_receive(_push_pr_head)
        self.assertTrue(
            ActionEvent.objects.filter(
                repo=self.repo_row, event_name="pull_request", action="synchronize", pull_number=pr_num
            ).exists()
        )

        # Process remaining SQL events via bounded management command
        out = io.StringIO()
        call_command("process_actions_events", "--repo-id", str(self.repo_row.pk), stdout=out)
        cmd_res = json.loads(out.getvalue())
        self.assertGreaterEqual(cmd_res["events_processed"], 4)

        # Pin expiry only purges after expiry AND once consuming attempts finish
        ActionSourcePin.objects.filter(pk=pr_pin.pk).update(
            expires_at=timezone.now() - timedelta(minutes=5)
        )
        # While attempt is pending, pin MUST NOT purge
        self.assertEqual(actions_sources.expire_pins(repo=self.repo_row), 0)
        ActionAttempt.objects.filter(repo=self.repo_row, status="pending").update(
            status="invalidated", reason="done"
        )
        self.assertEqual(actions_sources.expire_pins(repo=self.repo_row), 1)
        pr_pin.refresh_from_db()
        self.assertTrue(pr_pin.purged)

    def test_five_field_cron_dst_coalescing_and_uniqueness(self):
        # 1. Sub-5-minute cron rejected at approval
        c_fast = self.commit_files(
            {".github/workflows/fast.yml": TOO_FAST_SCHEDULE_WORKFLOW}, "add fast cron"
        )
        r_fast = self.owner.post(
            self.actions_url + "/approve",
            json.dumps({"path": ".github/workflows/fast.yml", "ref": c_fast, "version": "0", "request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(r_fast.status_code, 400)

        # 2. Valid schedule workflow approves and registers ActionScheduleEntry rows
        c_sched = self.commit_files(
            {".github/workflows/sched.yml": SCHEDULE_WORKFLOW}, "add valid cron"
        )
        pol = self.approve(".github/workflows/sched.yml", c_sched)
        entries = list(ActionScheduleEntry.objects.filter(policy_id=pol["id"]).order_by("entry_index"))
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].cron_expr, "*/15 * * * *")
        self.assertEqual(entries[1].timezone_name, "Europe/Berlin")

        # 3. IANA DST spring-forward gap (Europe/Berlin 2026-03-29 skips 02:00..02:59 -> 02:30 advances to 03:00 CEST = 01:00Z!)
        spec_berlin = actions_events.parse_cron("30 2 * * *", timezone_name="Europe/Berlin")
        before_spring = datetime(2026, 3, 29, 0, 0, tzinfo=dt_timezone.utc)  # 01:00 CET
        nxt_spring = actions_events.next_cron_utc(spec_berlin, before_spring)
        self.assertEqual(nxt_spring, datetime(2026, 3, 29, 1, 0, tzinfo=dt_timezone.utc))  # 03:00 CEST after gap!

        # 4. IANA DST autumn repeated local time (Europe/Berlin 2026-10-25 has two 02:30s -> fires ONCE at fold=0!)
        before_autumn = datetime(2026, 10, 25, 0, 0, tzinfo=dt_timezone.utc)  # 02:00 CEST (fold=0)
        first_autumn = actions_events.next_cron_utc(spec_berlin, before_autumn)
        self.assertEqual(first_autumn, datetime(2026, 10, 25, 0, 30, tzinfo=dt_timezone.utc))  # 02:30 CEST (fold=0)
        second_autumn = actions_events.next_cron_utc(spec_berlin, first_autumn)
        # MUST NOT fire again at 01:30 UTC (02:30 CET fold=1) — jumps to next day 2026-10-26 01:30 UTC!
        self.assertEqual(second_autumn, datetime(2026, 10, 26, 1, 30, tzinfo=dt_timezone.utc))

        # 5. Half-hour IANA offset (Asia/Kolkata UTC+05:30) and month boundary 00:00 never skipped
        spec_kolkata = actions_events.parse_cron("0 0 1 6 *", timezone_name="Asia/Kolkata")
        before_june = datetime(2026, 5, 31, 18, 0, tzinfo=dt_timezone.utc)  # 2026-05-31 23:30 IST
        nxt_kolkata = actions_events.next_cron_utc(spec_kolkata, before_june)
        self.assertEqual(nxt_kolkata, datetime(2026, 5, 31, 18, 30, tzinfo=dt_timezone.utc))  # 2026-06-01 00:00 IST

        # 6. Downtime coalescing + competing timer uniqueness
        base_due = datetime(2026, 5, 1, 10, 0, tzinfo=dt_timezone.utc)
        ActionScheduleEntry.objects.filter(pk=entries[0].pk).update(next_due_utc=base_due)
        now_after_downtime = datetime(2026, 5, 1, 10, 46, tzinfo=dt_timezone.utc)
        # Slots 10:00, 10:15, 10:30, 10:45 were due -> coalesce to 10:45 with 3 skipped slots!
        fired1 = actions_events.evaluate_due_schedules(repo=self.repo_row, now=now_after_downtime)
        self.assertEqual(fired1, 1)
        entries[0].refresh_from_db()
        self.assertEqual(entries[0].last_due_utc, datetime(2026, 5, 1, 10, 45, tzinfo=dt_timezone.utc))
        self.assertEqual(entries[0].skipped_slots, 3)

        # Competing timer re-evaluating the exact same slot creates ZERO duplicate ActionScheduleRun/Event
        ActionScheduleEntry.objects.filter(pk=entries[0].pk).update(
            next_due_utc=datetime(2026, 5, 1, 10, 45, tzinfo=dt_timezone.utc)
        )
        fired2 = actions_events.evaluate_due_schedules(repo=self.repo_row, now=now_after_downtime)
        self.assertEqual(fired2, 0)
        self.assertEqual(
            ActionScheduleRun.objects.filter(policy_id=pol["id"], entry_index=0).count(), 1
        )

    def test_m3_round1_review_regressions(self):
        """Regression suite covering all 15 Round 1 Codex findings on M3."""
        from django.test import override_settings
        from hosting.actions import workers as actions_workers
        from hosting.models import ActionJob

        # 1. GitHub glob ? and + repetition operators
        self.assertTrue(actions_events.match_ordered_globs("v11", ["v[0-9]+"]))
        self.assertFalse(actions_events.match_ordered_globs("v", ["v[0-9]+"]))
        self.assertTrue(actions_events.match_ordered_globs("README.md", ["*.md?"]))
        self.assertTrue(actions_events.match_ordered_globs("README.m", ["*.md?"]))
        self.assertFalse(actions_events.match_ordered_globs("README.mdd", ["*.md?"]))

        # 2. Automatic execution queues ActionAttempt(status='waiting') + ActionJob without trigger violation
        wf_auto = """name: Auto Queue
on:
  push:
    branches: ['main']
    paths: ['src/**']
  issues:
    types: [opened]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo auto
"""
        wf_sched_b = """name: Sched B
on:
  schedule:
    - cron: '*/30 * * * *'
jobs:
  sb:
    runs-on: ubuntu-latest
    steps:
      - run: echo sb
"""
        c1 = self.commit_files(
            {
                ".github/workflows/auto.yml": wf_auto,
                ".github/workflows/sched_a.yml": SCHEDULE_WORKFLOW,
                ".github/workflows/sched_b.yml": wf_sched_b,
                "src/a.txt": "v1\n",
            },
            "seed workflows",
        )
        self.approve(".github/workflows/auto.yml", c1)
        pol_a = self.approve(".github/workflows/sched_a.yml", c1)
        pol_b = self.approve(".github/workflows/sched_b.yml", c1)

        # Enroll eligible pool + enable Actions
        actions_workers.enroll_pool(
            name="m3-reg-pool",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest="b" * 64,
            enabled=True,
        )

        # 3. SQL-native event captures event-time default tip C1 before later push C2
        iss = self.member.post(
            self.url + "/issues",
            json.dumps({"title": "At C1", "body": "body", "request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(iss.status_code, 200)
        iss_ev = ActionEvent.objects.get(repo=self.repo_row, event_name="issues", action="opened")
        self.assertEqual(iss_ev.peeled_commit, c1)

        # Push C2 to main BEFORE processing iss_ev
        c2_holder = []

        def _push_c2():
            c2_holder.append(self.commit_files({"src/a.txt": "v2\n"}, "push c2"))

        self.simulate_receive(_push_c2)
        c2 = c2_holder[0]
        self.assertNotEqual(c1, c2)

        with override_settings(ACTIONS_ENABLED=True):
            # 4. Concurrent event processing on two pre-loaded copies creates ONLY 1 attempt
            copy_a = ActionEvent.objects.get(pk=iss_ev.pk)
            copy_b = ActionEvent.objects.get(pk=iss_ev.pk)
            r_a = actions_events._process_one_event(copy_a)
            r_b = actions_events._process_one_event(copy_b)
            self.assertEqual(r_a, "processed")
            self.assertEqual(r_b, "already_processed")

        iss_run = ActionRun.objects.get(repo=self.repo_row, event_name="issues")
        self.assertEqual(iss_run.source_commit, c1)  # Event-time tip C1, NOT live C2!
        self.assertEqual(iss_run.attempts.count(), 1)  # No duplicate attempt!
        att = iss_run.attempts.first()
        self.assertEqual(att.status, "waiting")  # Directly inserted waiting!
        self.assertEqual(ActionJob.objects.filter(attempt=att, status="waiting").count(), 1)

        # 5. One workflow's timer fires ONLY that workflow (not sched_b)
        entry_a = ActionScheduleEntry.objects.filter(policy_id=pol_a["id"]).first()
        due_t = datetime(2026, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
        ActionScheduleEntry.objects.filter(pk=entry_a.pk).update(next_due_utc=due_t)
        ActionScheduleEntry.objects.filter(policy_id=pol_b["id"]).update(
            next_due_utc=due_t + timedelta(days=5)
        )
        actions_events.evaluate_due_schedules(repo=self.repo_row, now=due_t + timedelta(minutes=1))
        sched_ev = ActionEvent.objects.filter(repo=self.repo_row, event_name="schedule").order_by("-id").first()
        actions_events._process_one_event(sched_ev)
        self.assertTrue(ActionRun.objects.filter(repo=self.repo_row, path=".github/workflows/sched_a.yml").exists())
        self.assertFalse(ActionRun.objects.filter(repo=self.repo_row, path=".github/workflows/sched_b.yml").exists())

        # 6. New-branch diff survives later main fast-forward before processing
        def _create_feat():
            git(self.work, "checkout", "-b", "feat-ff")
            self.commit_files({"src/new_feat.py": "x = 1\n"}, "feat commit", branch="feat-ff")
            git(self.work, "checkout", "main")

        self.simulate_receive(_create_feat)
        feat_push = ActionEvent.objects.filter(
            repo=self.repo_row, event_name="push", ref="refs/heads/feat-ff"
        ).order_by("-id").first()

        # Fast-forward main to feat-ff BEFORE feat_push is processed
        def _ff_main():
            git(self.work, "merge", "--ff-only", "feat-ff")
            git(self.work, "push", "origin", "HEAD:refs/heads/main")

        self.simulate_receive(_ff_main)

        # 7. Pin expiry MUST NOT purge a pin while a pending event still consumes it
        feat_pin = ActionSourcePin.objects.filter(repo=self.repo_row, event=feat_push).first()
        self.assertIsNotNone(feat_pin)
        ActionSourcePin.objects.filter(pk=feat_pin.pk).update(expires_at=timezone.now() - timedelta(minutes=10))
        self.assertEqual(actions_sources.expire_pins(repo=self.repo_row), 0)

        # Processing feat_push uses captured pre-push default_oid and still sees src/new_feat.py
        with locked(self.repo_row) as work:
            src_feat = actions_events._resolve_event_source(work, feat_push)
        self.assertIn("src/new_feat.py", src_feat["diff_info"]["files"])

        # 8. Annotated tag object survives tag deletion + git prune
        def _push_ann_tag():
            git(self.work, "tag", "-a", "v9.9.9", "-m", "annotated tag")
            git(self.work, "push", "origin", "refs/tags/v9.9.9")

        self.simulate_receive(_push_ann_tag)
        ann_ev = ActionEvent.objects.get(repo=self.repo_row, event_name="push", ref="refs/tags/v9.9.9")
        orig_tag_oid = ann_ev.after_oid
        self.assertNotEqual(orig_tag_oid, ann_ev.peeled_commit)
        git(self.work, "push", "origin", ":refs/tags/v9.9.9")
        git(self.bare, "prune")
        # Both commit AND original tag object survive in bare repo!
        from hosting.git import git as repo_git

        repo_git("cat-file", "-e", orig_tag_oid, repo=self.repo_row)
        repo_git("cat-file", "-e", ann_ev.peeled_commit, repo=self.repo_row)

        # 9. Source quota charges only what pins retain beyond ordinary refs: main still holds the 2 MiB
        # blob, so this pin adds nothing. History retained after branch deletion is covered by the
        # round-2 regression test.
        big_oid = self.commit_files({"big.bin": "Z" * (2 * 1024 * 1024)}, "add 2MB blob")
        big_pin = actions_sources.pin_source_commit(
            self.repo_row, event=None, ref="refs/heads/main", commit_oid=big_oid
        )
        self.assertLess(big_pin.byte_length, 2 * 1024 * 1024)

        # 10. Full action_event_immutable trigger protects payload, visibility_version, origin_run_id
        for sql, params in (
            ("UPDATE hosting_actionevent SET payload='{\"tampered\":1}' WHERE id=?", (iss_ev.pk,)),
            ("UPDATE hosting_actionevent SET visibility_version=99 WHERE id=?", (iss_ev.pk,)),
            ("UPDATE hosting_actionevent SET origin_run_id=123 WHERE id=?", (iss_ev.pk,)),
        ):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql, params)

        # 11. Failed pin installation keeps ActionPendingReceive as a recovery blocker (accept_gap=False)
        with locked(self.repo_row) as work:
            cap = actions_events.begin_receive(self.repo_row, actor=self.owner_user)
            actions_events.persist_pending_receive(self.repo_row, cap)
            self.commit_files({"src/failpin.py": "y = 2\n"}, "failpin")
            with patch("hosting.actions.sources.pin_source_commit", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    actions_events.finish_receive(work, accept_gap=False)
            self.assertTrue(ActionPendingReceive.objects.filter(repo=self.repo_row).exists())
            ActionPendingReceive.objects.filter(repo=self.repo_row).delete()

        # 12. >3,000 files does NOT bypass path filters (evaluates first 3,000 files)
        fake_paths = b"\x00".join(f"docs/f{i}.md".encode() for i in range(3005)) + b"\x00"
        with patch("hosting.actions.sources.git") as mock_git:
            mock_git.side_effect = [b"", b"", b"a" * 40 + b"\n", fake_paths]
            dinfo = actions_sources.diff_changed_files(
                self.repo_row, mode="push_two_dot", before_oid="a" * 40, after_oid="b" * 40
            )
        self.assertTrue(dinfo["truncated"])
        self.assertFalse(dinfo["run_on_timeout"])
        self.assertEqual(len(dinfo["files"]), 3000)
        matched_3k, reason_3k = actions_events.evaluate_trigger_filters(
            "push", "updated", "refs/heads/main", dinfo["files"], {"paths": ["src/**"]}, diff_info=dinfo
        )
        self.assertFalse(matched_3k)
        self.assertEqual(reason_3k, "paths_filtered")

        # 13. Fair durable cursor rotation prevents starving repository #33 across batches
        from hosting.models import Repository

        repos_extra = []
        for idx in range(33):
            r = Repository.objects.create(owner=self.owner_user, name=f"fair-{idx:02d}", ready=True)
            repos_extra.append(r)
            actions_events.capture_sql_event(
                r, "issues", "opened", f"fair-b1-{idx}", actor=self.owner_user, force_capture=True
            )
        # Clear pending events in self.repo_row so only fair-00..32 compete
        ActionEvent.objects.filter(repo=self.repo_row, status="pending").update(status="processed")
        actions_events.process_events(limit=32)
        # Replenish the first 32 repos; repo 33 MUST still get processed in batch 2 (zero starvation!)
        for idx in range(32):
            actions_events.capture_sql_event(
                repos_extra[idx], "issues", "opened", f"fair-b2-{idx}", actor=self.owner_user, force_capture=True
            )
        actions_events.process_events(limit=32)
        ev_33 = ActionEvent.objects.get(repo=repos_extra[32], origin_op="fair-b1-32")
        self.assertEqual(ev_33.status, "processed")

    def test_m3_round2_review_regressions(self):
        """Regressions for M3 Round 2: event-time default tips, history quota, expiry guards, pin recovery."""
        from hosting.errors import Limit
        from hosting.git import git as repo_git

        def ref_target(ref):
            out = repo_git("rev-parse", "--verify", "--quiet", ref, repo=self.repo_row, missing_ok=True)
            return (out or b"").decode().strip()

        c1 = self.commit_files(
            {".github/workflows/tag.yml": TAG_AND_PR_WORKFLOW, "src/a.txt": "v1\n"}, "seed"
        )
        self.approve(".github/workflows/tag.yml", c1)

        # Finding 3: an event captured while the default branch is missing never adopts a later tip.
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        missing_ev = actions_events.capture_sql_event(
            self.repo_row, "issues", "opened", "r2-missing-default", actor=self.owner_user, force_capture=True
        )
        self.assertEqual(missing_ev.peeled_commit, "")
        git(self.bare, "update-ref", "refs/heads/main", c1)
        with locked(self.repo_row) as work:
            resolved = actions_events._resolve_event_source(work, missing_ev)
        self.assertEqual(resolved, {"ok": False, "reason": "missing_default_branch"})

        # Finding 7: the quota measures full retained history, not only the pinned tip tree.
        git(self.work, "checkout", "-b", "bigtmp")
        self.commit_files({"big.bin": "Q" * (2 * 1024 * 1024)}, "add big blob", branch="bigtmp")
        (self.work / "big.bin").unlink()
        tip = self.commit_files({}, "drop big blob", branch="bigtmp")
        git(self.work, "checkout", "main")
        git(self.bare, "update-ref", "-d", "refs/heads/bigtmp")
        with patch.object(actions_sources, "MAX_SOURCE_BYTES_PER_REPO", 1024 * 1024):
            with self.assertRaises(Limit):
                actions_sources.pin_source_commit(self.repo_row, event=None, ref="refs/heads/bigtmp", commit_oid=tip)
        self.assertFalse(ActionSourcePin.objects.filter(repo=self.repo_row, commit_oid=tip).exists())
        hist_pin = actions_sources.pin_source_commit(
            self.repo_row, event=None, ref="refs/heads/bigtmp", commit_oid=tip
        )
        self.assertGreaterEqual(hist_pin.byte_length, 2 * 1024 * 1024)
        # Existing pins count toward the total, so a second small pin is refused once the quota is full.
        with patch.object(actions_sources, "MAX_SOURCE_BYTES_PER_REPO", 1024 * 1024):
            with self.assertRaises(Limit):
                actions_sources.pin_source_commit(self.repo_row, event=None, ref="refs/heads/main", commit_oid=c1)

        # Finding 6: expiry keeps a pin that a pending event still needs through before/base/default OIDs.
        ActionSourcePin.objects.filter(pk=hist_pin.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        for field, kwargs in (
            ("before_oid", {"before_oid": tip, "after_oid": c1, "peeled_commit": c1, "ref": "refs/heads/x"}),
            ("base_oid", {"base_oid": tip, "head_oid": c1}),
            ("payload.default_oid", {"payload": {"default_oid": tip}}),
        ):
            with self.subTest(field=field):
                ev = actions_events.capture_sql_event(
                    self.repo_row, "push", "updated", f"r2-expiry-{field}", actor=self.owner_user,
                    force_capture=True, **kwargs,
                )
                self.assertEqual(actions_sources.expire_pins(repo=self.repo_row), 0)
                self.assertEqual(ref_target(hist_pin.pin_ref), tip)
                ActionEvent.objects.filter(pk=ev.pk).update(status="processed")
        self.assertEqual(actions_sources.expire_pins(repo=self.repo_row), 1)
        self.assertEqual(ref_target(hist_pin.pin_ref), "")

        # Finding 15: a crash after the pin row commits but before its refs exist is repaired on recovery.
        class Crash(BaseException):
            pass

        real_git = actions_sources.git

        def crashing_git(*args, **kwargs):
            if args and args[0] == "update-ref":
                raise Crash()
            return real_git(*args, **kwargs)

        with locked(self.repo_row) as work:
            cap = actions_events.begin_receive(self.repo_row, actor=self.owner_user)
            actions_events.persist_pending_receive(self.repo_row, cap)
            git(self.work, "tag", "-a", "v7.0.0", "-m", "crash tag")
            git(self.work, "push", "origin", "refs/tags/v7.0.0")
            with patch("hosting.actions.sources.git", side_effect=crashing_git):
                with self.assertRaises(Crash):
                    actions_events.finish_receive(work, accept_gap=False)
            self.assertTrue(ActionPendingReceive.objects.filter(repo=self.repo_row).exists())
            torn = ActionSourcePin.objects.get(repo=self.repo_row, event__ref="refs/tags/v7.0.0", purged=False)
            self.assertEqual(ref_target(torn.pin_ref), "")
            self.assertFalse(actions_sources.has_pinned_source(self.repo_row, "f" * 40))

            actions_events.finish_receive(work, accept_gap=False)
        self.assertFalse(ActionPendingReceive.objects.filter(repo=self.repo_row).exists())
        tag_ev = ActionEvent.objects.get(repo=self.repo_row, event_name="push", ref="refs/tags/v7.0.0")
        self.assertEqual(ref_target(torn.pin_ref), tag_ev.peeled_commit)
        self.assertEqual(ref_target(f"{torn.pin_ref}-tag"), tag_ev.after_oid)
        self.assertEqual(
            ActionSourcePin.objects.filter(repo=self.repo_row, event=tag_ev, purged=False).count(), 1
        )
