import io
import json
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings

from hosting import observations, proposal_store
from hosting.errors import Unavailable
from hosting.models import (
    Activity,
    CommunityNotice,
    Estimate,
    MergeAttempt,
    PendingReceive,
    ProposalRevision,
    Pull,
    Repository,
    Run,
)

from .base import git
from .test_community import CommunityCase
from .test_reviews import key


class ProposalTests(CommunityCase):
    def setUp(self):
        super().setUp()
        fork = self.ok(self.member, self.url + "/forks", name="private-copy")
        self.copy = self.bare.parent / f"{fork['id']}.git"
        self.branches = dict(source_id=str(fork["id"]), head="main", base="main")
        self.preview = self.url + "/fork-preview"
        self.open = self.url + "/fork-pulls"
        self.update = self.detail + "/fork-revisions"
        self.ref = "refs/git-platform/proposals/1/1"
        self.first = self.advance()
        self.pin = dict(base_oid=self.base, head_oid=self.first)
        self.create_data = dict(
            **self.branches,
            **self.pin,
            upstream_name="relay",
            confirm="publish-history",
            visibility_version="1",
            source_visibility_version="0",
            generation="0",
            title="Contribute",
            body="",
            request_id=key(),
        )
        self.submitted = dict(number=1, head_oid=self.first, generation=1)
        self.repo_row = Repository.objects.get(pk=1)

    def advance(self):
        self.file.write_text("after\n" + key() + "\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "update")
        git(self.work, "push", str(self.copy), "HEAD:refs/heads/main")
        return git(self.work, "rev-parse", "HEAD")

    def submit(self):
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        self.assertTrue(self.owner.get(self.detail).json()["fork"]["ready"])

    def revise(self, head, generation):
        return dict(
            **{
                k: v
                for k, v in self.create_data.items()
                if k not in ("title", "body", "head_oid", "generation", "request_id")
            },
            head_oid=head,
            generation=str(generation),
            request_id=key(),
        )

    def recover(self):
        call_command("reconcile_proposals", "1", stdout=io.StringIO())

    def test_rename_between_preview_and_publish_requires_new_consent(self):
        preview = self.member.get(self.preview, self.branches).json()
        self.assertEqual(preview["upstream_name"], "relay")
        self.change("/rename", name="renamed")
        self.error(
            self.write(self.member, self.open, **self.create_data), 409, "visibility_changed"
        )
        git(self.bare, "cat-file", "-e", self.first, success=False)
        self.create_data["upstream_name"] = "renamed"
        self.submit()

    def test_private_history_preview_retained_after_source_loss_and_squash(self):
        self.assertEqual(
            self.member.get(self.url + "/fork-sources").json(),
            {"items": [{"id": 2, "name": "private-copy"}]},
        )
        self.assertEqual(
            self.member.get(self.preview, self.branches).json(),
            dict(
                **self.pin,
                source_id=2,
                upstream_name="relay",
                head="main",
                base="main",
                generation=0,
                visibility_version=1,
                source_visibility_version=0,
                merge_base_oid=self.base,
                files=["notes.txt"],
            ),
        )
        git(self.bare, "cat-file", "-e", self.first, success=False)
        secret = git(self.copy, "commit-tree", self.first + "^{tree}", "-m", "secret")
        git(self.copy, "update-ref", "refs/heads/secret", secret)
        git(self.copy, "tag", "secret", secret)
        call_command("refresh_discovery", "1", stdout=io.StringIO())
        estimate = Estimate.objects.get(repo_id=1)
        self.submit()
        self.assertTrue(Estimate.objects.filter(pk=estimate.pk, tip=estimate.tip).exists())
        self.assertEqual(git(self.bare, "rev-parse", self.ref), self.first)
        git(self.bare, "cat-file", "-e", secret, success=False)
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.base)
        self.assertFalse(git(self.bare, "tag"))
        public = self.client.get(self.detail).json()
        self.assertEqual(public["head"], "alex:main")
        self.assertNotIn("private-copy", json.dumps(public))
        self.assertEqual(
            public["fork"],
            dict(
                generation=1,
                ref=self.ref,
                ready=True,
                head_oid=self.first,
                branch="main",
                source_id=None,
                can_update=False,
                can_comment=False,
            ),
        )
        self.assertEqual(
            self.member.get(self.detail).json()["fork"],
            public["fork"] | dict(source_id=2, can_update=True, can_comment=True),
        )
        self.assertEqual(
            self.client.get(self.pulls + "?fields=head").json()["items"], [dict(head="alex:main")]
        )
        self.assertNotIn("fork", self.client.get(self.pulls).json()["items"][0])
        self.change("/rename", name="renamed")
        self.copy.rename(self.root / "offline")
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        self.assertEqual(
            self.client.get(self.detail + "/files").json()["revision"]["head_oid"], self.first
        )
        self.assertIn(
            "+after",
            self.client.get(self.detail + "/patch", dict(**self.pin, path="notes.txt")).json()[
                "text"
            ],
        )
        self.ok(self.owner, self.detail + "/merge", **self.pin, generation="1", method="squash")
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", "main"), self.base)
        self.assertEqual(
            git(self.bare, "rev-parse", "main^{tree}"),
            git(self.bare, "rev-parse", self.ref + "^{tree}"),
        )
        self.assertTrue(self.owner.get(self.url + "/merges/1").json()["result"]["verified"])
        self.assertEqual(Activity.objects.count(), 1)

    def test_update_reopen_queue_and_return_to_earlier_commit(self):
        self.submit()
        for state in ("closed", "open"):
            self.ok(self.owner, self.detail + "/state", generation="1", state=state)
        reopened = self.member.get(self.detail).json()["fork"]
        self.assertEqual((reopened["ref"], reopened["generation"]), (self.ref, 2))
        self.ok(
            self.owner,
            self.url + "/merge-policy",
            branch="main",
            version="0",
            protected="true",
            approvals="1",
            checks="unit",
            queue_only="true",
        )

        def approve(generation):
            self.ok(
                self.owner,
                self.detail + "/decisions",
                **self.pin,
                generation=generation,
                decision="approve",
                body="",
            )
            self.ok(
                self.owner,
                self.detail + "/checks",
                **self.pin,
                generation=generation,
                name="unit",
                status="success",
            )
            self.ok(
                self.owner,
                self.detail + "/queue",
                **self.pin,
                generation=generation,
                method="merge",
            )

        approve("2")
        second = self.advance()
        self.assertEqual(
            self.client.get(self.detail + "/review").json()["revision"]["head_oid"], self.first
        )
        preview = self.member.get(self.preview, dict(**self.branches, number="1")).json()
        self.assertEqual((preview["generation"], preview["head_oid"]), (2, second))
        revision = self.revise(second, 2)
        for _ in range(2):
            self.assertEqual(
                self.ok(self.member, self.update, **revision),
                dict(number=1, generation=3, head_oid=second),
            )
        self.assertEqual(MergeAttempt.objects.get().status, "stale")
        git(self.copy, "update-ref", "refs/heads/main", self.first)
        self.ok(self.member, self.update, **self.revise(self.first, 3))
        self.assertEqual(git(self.bare, "rev-parse", self.ref), self.first)
        self.assertEqual(git(self.bare, "rev-parse", self.ref[:-1] + "3"), second)
        summary = self.client.get(self.detail + "/review").json()
        self.assertEqual(summary["generation"], 4)
        self.assertEqual(
            summary["blockers"], ["approvals_missing", "checks_required", "queue_only"]
        )
        self.assertEqual(summary["decisions"], [])
        self.assertEqual(len(self.owner.get(self.detail + "/reviews").json()["items"]), 1)
        self.assertEqual(
            [x["kind"] for x in self.owner.get(self.inbox).json()["items"]],
            ["fork_update", "fork_update", "fork_pull"],
        )
        approve("4")
        call_command("process_merge_queue", "1", stdout=io.StringIO())
        self.assertEqual(
            git(self.bare, "show", "-s", "--format=%P", "main"), self.base + " " + self.first
        )

    def test_author_only_comment_rights_and_replay_scope(self):
        self.submit()
        self.create()
        data = dict(**self.pin, body="New comment", request_id=key())
        self.ok(self.member, self.detail + "/comments", **data)
        self.error(self.write(self.member, self.pulls + "/2/comments", **data), 403, "forbidden")
        self.ok(self.owner, self.detail + "/comments", **data)
        thread = dict(**self.pin, body="Question", path="notes.txt", side="new", line="1")
        url = self.detail + "/threads"
        self.ok(self.owner, url, **thread)
        self.ok(self.member, url, **thread)
        self.ok(self.member, url + "/1/replies", body="answer")
        self.ok(self.owner, url + "/2/replies", body="thanks")
        self.error(self.write(self.member, url + "/1/state", state="resolved"), 403, "forbidden")
        self.ok(self.member, url + "/2/state", state="resolved")
        notices = self.member.get(self.inbox).json()["items"]
        self.assertEqual([n["kind"] for n in notices], ["fork_comment"] * 3)
        self.assertEqual(
            set(notices[0]), {"id", "repo_id", "kind", "number", "actor", "created_at"}
        )
        self.error(
            self.write(
                self.member,
                self.detail + "/decisions",
                **self.pin,
                generation="1",
                decision="approve",
                body="",
            ),
            403,
            "forbidden",
        )
        self.change("/community", outside="false", version="1")
        self.error(
            self.write(self.member, self.detail + "/comments", **data), 409, "community_closed"
        )
        self.error(self.write(self.member, self.open, **self.create_data), 409, "community_closed")
        self.assertFalse(self.member.get(self.detail).json()["fork"]["can_comment"])
        self.ok(self.owner, self.detail + "/comments", **data)
        self.publish("private")
        self.assertFalse(self.member.get(self.inbox).json()["items"])

    def test_manual_automatic_and_direct_sql_workflow_exclusion(self):
        self.submit()
        definition = dict(
            branch="main",
            triggers=["pull"],
            interval=0,
            steps=[dict(name="test", argv=["/usr/bin/true"], seconds=1)],
        )
        flow = self.ok(
            self.owner,
            self.url + "/automation/workflows",
            name="tests",
            version="0",
            definition=json.dumps(definition),
        )
        self.error(
            self.write(
                self.owner,
                self.detail + "/runs",
                workflow_id=str(flow["id"]),
                generation="1",
                **self.pin,
            ),
            409,
            "run_unavailable",
        )
        self.assertEqual(observations.scan(self.repo_row), (0, 0, 0))
        self.assertFalse(Run.objects.exists())
        self.sql_denied(
            """INSERT INTO hosting_run(repo_id,workflow_id,"trigger",ref,oid,actor_id,authority,created_at,status,steps,cancel_requested,pull_id,base_oid,generation)
            VALUES(1,1,'pull','alex:main',%s,1,'automatic',CURRENT_TIMESTAMP,'waiting','[]',0,1,%s,1)""",
            [self.first, self.base],
        )
        self.ok(
            self.owner,
            self.url + "/merge-policy",
            branch="main",
            version="0",
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )
        self.ok(
            self.owner,
            self.url + "/automation/requirements",
            branch="main",
            version="1",
            workflows="tests",
        )
        self.assertEqual(
            self.member.get(self.detail + "/review").json()["blockers"], ["checks_required"]
        )
        self.error(self.member.get(self.detail + "/runner-checks"), 403, "forbidden")
        self.error(
            self.write(
                self.owner, self.detail + "/merge", **self.pin, generation="1", method="merge"
            ),
            409,
            "merge_blocked",
        )

    def test_validation_and_authority_precedence(self):
        self.error(self.client.get(self.preview), 401, "auth_required")
        self.error(self.scoped("lab", "write").get(self.url + "/fork-sources"), 403, "forbidden")
        self.error(self.owner.get(self.preview, self.branches), 404, "fork_not_found")
        self.error(
            self.member.get(self.preview, self.branches | dict(source_id="1")),
            404,
            "fork_not_found",
        )
        self.error(
            self.member.get(self.preview, self.branches | dict(base="gone")), 404, "ref_not_found"
        )
        self.error(
            self.member.get(self.preview, self.branches | dict(head="bad:ref")),
            400,
            "invalid_input",
        )
        self.error(
            self.member.get(self.preview, self.branches | dict(base="fix/http", head="fix/http")),
            400,
            "invalid_input",
        )
        for change, code in (
            (dict(confirm="yes"), "invalid_input"),
            (dict(title=" "), "invalid_input"),
            (dict(source_visibility_version="1", generation="1"), "visibility_changed"),
            (dict(head_oid=self.base), "revision_changed"),
            (dict(base="gone"), "revision_changed"),
        ):
            self.error(
                self.write(self.member, self.open, **self.create_data | change),
                400 if code == "invalid_input" else 409,
                code,
            )
        self.submit()
        revision = self.revise(self.first, 1)
        self.error(self.write(self.owner, self.update, **revision), 403, "forbidden")
        self.error(
            self.write(self.member, self.update, **revision | dict(head="another")),
            400,
            "invalid_input",
        )
        self.error(
            self.write(self.member, self.update, **revision | dict(generation="0")),
            409,
            "revision_changed",
        )
        self.error(self.write(self.member, self.update, **revision), 409, "proposal_unavailable")
        self.error(
            self.write(self.member, self.open, **self.create_data | dict(title="other")),
            409,
            "request_id_conflict",
        )
        self.ok(self.owner, self.detail + "/state", generation="1", state="closed")
        self.error(
            self.write(self.member, self.update, **revision | dict(generation="0")),
            409,
            "proposal_unavailable",
        )
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)

    def test_git_failure_and_visibility_interval_discard_results(self):
        snapshot = proposal_store.snapshot
        for pk in (1, 2):
            for fail in (False, True):

                def interval(*args, pk=pk, fail=fail):
                    result = snapshot(*args)
                    repo = Repository.objects.filter(pk=pk)
                    repo.update(visibility="private" if pk == 1 else "public")
                    repo.update(visibility="public" if pk == 1 else "private")
                    if fail:
                        raise Unavailable("Git")
                    return result

                with patch.object(proposal_store, "snapshot", interval):
                    self.error(
                        self.member.get(self.preview, self.branches), 409, "visibility_changed"
                    )
        with patch.object(proposal_store, "GIT_LIMIT", 8):
            self.error(self.member.get(self.preview, self.branches), 413, "limit_exceeded")
        self.assertFalse(Pull.objects.exists())
        git(self.bare, "cat-file", "-e", self.first, success=False)

    def test_symbolic_pin_is_unavailable_even_at_same_oid(self):
        self.submit()
        git(self.bare, "update-ref", "refs/heads/copy", self.first)
        git(self.bare, "symbolic-ref", self.ref, "refs/heads/copy")
        self.assertEqual(git(self.bare, "rev-parse", self.ref), self.first)
        self.error(self.member.get(self.detail + "/review"), 503, "service_unavailable")

    @override_settings(REVIEW_ROUTES=["openai-api"])
    def test_wrong_pin_never_falls_back_to_branch(self):
        self.submit()
        self.ok(self.owner, self.url + "/advice-policy", routes="openai-api", version="0")
        args = dict(**self.pin, generation="1", route="openai-api", model="test", version="1")
        self.assertTrue(self.owner.get(self.detail + "/advice-preview", args).json()["files"])
        git(self.bare, "update-ref", self.ref, self.head)
        self.error(self.member.get(self.detail + "/files"), 409, "comparison_unavailable")
        self.assertIsNone(self.owner.get(self.detail + "/review").json()["revision"])
        self.error(
            self.owner.get(self.detail + "/advice-preview", args), 409, "comparison_unavailable"
        )
        self.error(
            self.write(self.member, self.detail + "/comments", **self.pin, body="test"),
            409,
            "comparison_unavailable",
        )
        self.error(
            self.write(
                self.owner, self.detail + "/merge", **self.pin, generation="1", method="merge"
            ),
            409,
            "comparison_unavailable",
        )
        with self.assertRaises(CommandError):
            self.recover()

    def test_pending_replay_and_recovery_preserve_wrong_ref_and_locks(self):
        original = proposal_store.index
        with patch.object(proposal_store, "index") as index:

            def fail_import(run, pack):
                if getattr(run, "__self__", None):
                    raise Unavailable("Git")
                return original(run, pack)

            index.side_effect = fail_import
            self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        pending = self.member.get(self.detail).json()["fork"]
        self.assertFalse(pending["ready"] or pending["can_update"])
        self.assertIsNone(pending["source_id"])
        self.assertTrue(pending["can_comment"])
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        self.error(
            self.write(self.member, self.detail + "/comments", **self.pin, body="test"),
            503,
            "service_unavailable",
        )
        self.error(self.member.get(self.preview, self.branches), 503, "service_unavailable")
        self.error(
            self.write(self.owner, self.detail + "/state", state="closed", generation="1"),
            503,
            "service_unavailable",
        )
        git(self.bare, "cat-file", "-e", self.first, success=False)
        git(self.bare, "update-ref", self.ref, self.base)
        with self.assertRaises(CommandError):
            self.recover()
        self.assertEqual(git(self.bare, "rev-parse", self.ref), self.base)
        git(self.bare, "update-ref", self.ref, self.first)
        lock = self.bare / (self.ref + ".lock")
        lock.touch()
        with self.assertRaises(CommandError):
            self.recover()
        self.assertTrue(ProposalRevision.objects.get().pack)
        lock.unlink()
        # Restore a copy containing the exact ref but missing its pack.
        for file in (self.bare / "objects/pack").glob("pack-*"):
            file.unlink()
        git(self.bare, "cat-file", "-e", self.first, success=False)
        self.copy.rename(self.root / "lost")
        self.recover()
        self.recover()
        self.assertIsNone(ProposalRevision.objects.get().pack)
        self.assertTrue(self.client.get(self.detail).json()["fork"]["ready"])
        git(self.bare, "cat-file", "-e", self.first)

    def test_external_pull_requires_first_revision_at_commit(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Pull.objects.create(
                repo=self.repo_row,
                number=1,
                author_id=self.repo_row.owner_id,
                request_id=key(),
                head="lab:topic",
                base="main",
                title="Orphan",
                body="",
            )
            connection.check_constraints()
        self.assertFalse(Pull.objects.exists())

    def test_external_pull_refuses_ascii_control_bytes_before_commit(self):
        for control in ("\t", "\x01", "\x1f", "\x7f"):
            with (
                self.subTest(control=control),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Pull.objects.create(
                    repo=self.repo_row,
                    number=1,
                    author_id=self.repo_row.owner_id,
                    request_id=key(),
                    head="lab:" + control,
                    base="main",
                    title="Invalid",
                    body="",
                )

    def test_git_branch_is_not_trimmed_like_prose(self):
        name = "\u00a0"
        git(self.copy, "update-ref", "refs/heads/" + name, self.first)
        preview = self.member.get(self.preview, self.branches | dict(head=name)).json()
        self.assertEqual(preview["head"], name)
        self.ok(self.member, self.open, **self.create_data | dict(head=name))
        self.assertEqual(ProposalRevision.objects.get().branch, name)

    def test_sql_pins_edges_and_transitions(self):
        self.submit()
        for assignment in (
            "generation=2",
            "ref='refs/heads/main'",
            "size=0",
            "pack=x'00'",
            "head_oid=base_oid",
            "fork_id=9",
            "repo_id=2",
        ):
            self.sql_denied("UPDATE hosting_proposalrevision SET " + assignment)
        self.sql_denied("UPDATE hosting_pulllifecycle SET generation=2")
        self.sql_denied("UPDATE hosting_fork SET source_id=2")
        self.sql_denied("DELETE FROM hosting_fork")
        self.sql_denied("DELETE FROM hosting_proposalrevision")
        self.sql_denied("DELETE FROM hosting_proposalidentity")
        self.sql_denied("INSERT OR REPLACE INTO hosting_fork SELECT * FROM hosting_fork")
        self.sql_denied(
            "INSERT OR REPLACE INTO hosting_proposalrevision SELECT * FROM hosting_proposalrevision"
        )
        self.sql_denied(
            """INSERT INTO hosting_mergeattempt(generation,base_oid,head_oid,created_at,method,queued,status,target_ref,source_ref,session_digest,actor_id,pull_id)
            VALUES(1,%s,%s,CURRENT_TIMESTAMP,'merge',0,'waiting','refs/heads/main','refs/heads/alex:main',lower(hex(randomblob(32))),1,1)""",
            [self.base, self.first],
        )
        self.assertEqual(CommunityNotice.objects.count(), 1)
        PendingReceive.objects.create(repo=self.repo_row)
        self.error(self.member.get(self.preview, self.branches), 503, "service_unavailable")
        self.assertTrue(PendingReceive.objects.exists())

    def test_long_source_branch_exact_ref_and_provenance(self):
        name = "features/" + ("a" * 150) + "/" + ("b" * 125)
        git(self.copy, "update-ref", "refs/heads/" + name, self.first)
        self.assertEqual(
            self.member.get(self.preview, self.branches | dict(head=name)).json()["head_oid"],
            self.first,
        )
        self.ok(self.member, self.open, **self.create_data | dict(head=name))
        self.assertEqual(self.member.get(self.detail).json()["head"], "alex:" + name)
        unrelated = self.post(self.member, "/api/v1/repos", name="other").json()
        self.error(
            self.member.get(self.preview, self.branches | dict(source_id=str(unrelated["id"]))),
            404,
            "fork_not_found",
        )
        self.ok(
            self.member,
            "/api/v1/repos/2/visibility",
            visibility="public",
            confirm="alex/private-copy",
        )
        nested = self.ok(self.member, "/api/v1/repos/2/forks", name="nested")
        self.error(
            self.member.get(self.preview, self.branches | dict(source_id=str(nested["id"]))),
            404,
            "fork_not_found",
        )
        self.assertEqual(
            self.member.get(self.url + "/fork-sources").json()["items"],
            [dict(id=2, name="private-copy")],
        )

    def test_quotas_before_disclosure_and_replay_when_full(self):
        for n in range(10):
            data = self.create_data if not n else self.create_data | dict(request_id=key())
            self.assertEqual(self.ok(self.member, self.open, **data)["number"], n + 1)
        latest = self.advance()
        self.error(
            self.write(
                self.member, self.open, **self.create_data | dict(request_id=key(), head_oid=latest)
            ),
            413,
            "limit_exceeded",
        )
        git(self.bare, "cat-file", "-e", latest, success=False)
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        for generation in range(1, 20):
            head = latest if generation % 2 else self.first
            git(self.copy, "update-ref", "refs/heads/main", head)
            data = self.revise(head, generation)
            self.assertEqual(
                self.ok(self.member, self.update, **data)["generation"], generation + 1
            )
        git(self.copy, "update-ref", "refs/heads/main", self.first)
        self.error(
            self.write(self.member, self.update, **self.revise(self.first, 20)),
            413,
            "limit_exceeded",
        )
        self.assertEqual(self.ok(self.member, self.update, **data)["generation"], 20)
        self.assertEqual(ProposalRevision.objects.count(), 29)

    def test_admission_rechecks_access_both_tips_and_visibility(self):
        snapshot = proposal_store.snapshot

        def change(*args):
            result = snapshot(*args)
            git(self.copy, "update-ref", "refs/heads/main", self.head)
            return result

        with patch.object(proposal_store, "snapshot", change):
            self.error(
                self.write(self.member, self.open, **self.create_data), 409, "revision_changed"
            )
        git(self.copy, "update-ref", "refs/heads/main", self.first)

        def rename(*args):
            result = snapshot(*args)
            self.change("/rename", name="renamed")
            return result

        with patch.object(proposal_store, "snapshot", rename):
            self.error(
                self.write(self.member, self.open, **self.create_data), 409, "visibility_changed"
            )

        self.create_data["upstream_name"] = "renamed"

        def revoke(*args):
            result = snapshot(*args)
            call_command("revoke_token", "alex")
            return result

        with patch.object(proposal_store, "snapshot", revoke):
            self.error(
                self.write(self.member, self.open, **self.create_data), 401, "invalid_credentials"
            )
        self.assertFalse(Pull.objects.exists())
        git(self.bare, "cat-file", "-e", self.first, success=False)

    def test_git_children_inherit_both_writer_descriptors_and_busy_is_distinct(self):
        from hosting import git as adapter
        from hosting.publication import locked

        observed = []
        running = adapter._running

        def capture(command, env, stream, pass_fds):
            observed.append(pass_fds)
            return running(command, env, stream, pass_fds)

        with patch.object(adapter, "_running", capture):
            self.submit()
        self.assertTrue(observed)
        self.assertEqual(len({frozenset(fds) for fds in observed}), 1)
        self.assertEqual(len(set(observed[0])), 2)
        with locked(self.repo_row), patch("hosting.publication.LOCK_TIMEOUT", 0):
            with self.assertRaisesMessage(CommandError, "busy"):
                self.recover()
            self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
            self.error(self.member.get(self.preview, self.branches), 503, "service_unavailable")

    def test_private_interval_after_commit_discards_reply_but_preserves_receipt(self):
        recover = proposal_store.recover

        def interval(work):
            was_pending = work.repo.proposalrevision_set.filter(pack__isnull=False).exists()
            recover(work)
            if was_pending:
                repo = Repository.objects.filter(pk=work.repo.pk)
                repo.update(visibility="private")
                repo.update(visibility="public")

        with patch.object(proposal_store, "recover", interval):
            self.error(
                self.write(self.member, self.open, **self.create_data), 409, "visibility_changed"
            )
        self.assertEqual(self.ok(self.member, self.open, **self.create_data), self.submitted)
        self.assertEqual(git(self.bare, "rev-parse", self.ref), self.first)
        self.assertEqual(ProposalRevision.objects.count(), 1)

    def test_unrelated_history_and_bad_paths_never_import(self):
        tree = git(self.copy, "rev-parse", "main^{tree}")
        root = git(self.copy, "commit-tree", tree, "-m", "other root")
        git(self.copy, "update-ref", "refs/heads/new", root)
        self.error(
            self.member.get(self.preview, self.branches | dict(head="new")), 400, "invalid_input"
        )
        self.error(
            self.write(
                self.member, self.open, **self.create_data | dict(head="new", head_oid=root)
            ),
            400,
            "invalid_input",
        )
        git(self.bare, "cat-file", "-e", root, success=False)
        with patch("hosting.reviews.FILE_LIMIT", 0):
            self.error(
                self.write(self.member, self.open, **self.create_data), 413, "limit_exceeded"
            )
        git(self.bare, "cat-file", "-e", self.first, success=False)
        self.assertFalse(ProposalRevision.objects.exists())
