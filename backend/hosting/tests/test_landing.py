import io
import json
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client

from hosting.access import digest
from hosting.models import (
    Audit,
    Grant,
    Issuance,
    MergeAttempt,
    Pull,
    PullLifecycle,
    Repository,
    Team,
    TeamMember,
    Token,
)

from .base import git
from .test_reviews import ReviewCase, key

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "wiki/fixtures/landing.json").read_text()
)


class LandingCase(ReviewCase):
    def setUp(self):
        super().setUp()
        call_command("grant", "lab/relay", "alex", "writer")
        self.create()
        self.repo_row = Repository.objects.get()
        self.pull = Pull.objects.get()
        self.pin = {"generation": "1", **self.tips}
        self.policy_url = self.url + "/merge-policy"
        self.rule = dict(
            branch="main",
            version="0",
            protected="true",
            approvals="1",
            checks="tests",
            queue_only="false",
        )
        self.attempts = self.url + "/merges"
        self.client.defaults["HTTP_HOST"] = "127.0.0.1:8000"

    def write(self, path, client=None, **data):
        response = self.post(client or self.owner, path, **{"request_id": key(), **data})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def review(self, client=None):
        response = (client or self.owner).get(self.detail + "/review")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def decide(self, decision="approve", client=None):
        return self.write(
            self.detail + "/decisions",
            client or self.member,
            **self.pin,
            decision=decision,
            body="Notes",
        )

    def check(self, status="success"):
        return self.write(self.detail + "/checks", **self.pin, status=status, name="tests")

    def submit(self, action="merge", method="merge", client=None, **extra):
        return self.write(self.detail + "/" + action, client, method=method, **self.pin, **extra)[
            "id"
        ]

    def show(self, pk):
        response = self.owner.get(f"{self.attempts}/{pk}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def operate(self, name="process_merge_queue", **options):
        output = io.StringIO()
        call_command(name, str(self.repo_row.pk), stdout=output, **options)
        return output.getvalue()


class LandingTests(LandingCase):
    def test_manual_requirements_and_effective_history(self):
        self.assertEqual(set(self.review()), set(EXAMPLES["review"]))
        self.assertFalse(self.review()["can_decide"])
        self.assertTrue(self.review(self.member)["can_decide"])
        self.error(
            self.post(
                self.owner,
                self.detail + "/decisions",
                **self.pin,
                decision="approve",
                body="",
                request_id=key(),
            ),
            403,
            "forbidden",
        )
        self.error(
            self.post(
                self.member,
                self.detail + "/checks",
                **self.pin,
                name="tests",
                status="success",
                request_id=key(),
            ),
            403,
            "forbidden",
        )
        self.decide("request_changes")
        self.assertEqual(self.review()["blockers"], ["changes_requested"])
        self.write(self.policy_url, **self.rule)
        self.check("failure")
        self.assertEqual(
            self.review()["blockers"], ["changes_requested", "approvals_missing", "checks_required"]
        )
        self.decide()
        self.decide("withdraw")
        self.assertEqual(self.review()["decisions"], [])
        self.decide()
        self.assertNotIn("body", self.review()["decisions"][0])
        self.check()
        self.assertEqual(self.review()["blockers"], [])
        self.assertEqual(
            [r["status"] for r in self.owner.get(self.detail + "/checks").json()["items"]],
            ["success", "failure"],
        )
        rows = self.member.get(self.detail + "/reviews").json()["items"]
        self.assertEqual(
            [row["decision"] for row in rows], ["approve", "withdraw", "approve", "request_changes"]
        )
        self.assertEqual(rows[0]["body"], "Notes")
        self.assertEqual(
            self.member.get(self.detail + "/reviews?before=" + str(rows[2]["id"])).json()["items"],
            rows[3:],
        )
        team = Team.objects.create(repo=self.repo_row, name="dev", role="writer")
        user = User.objects.get(username="alex")
        TeamMember.objects.create(team=team, user=user)
        Grant.objects.filter(user=user).delete()
        Token.objects.filter(user=user).delete()
        self.assertEqual(self.review()["blockers"], [])
        team.delete()
        self.assertEqual(self.review()["blockers"], ["approvals_missing"])

    def test_owner_eligible_and_scoped_tokens(self):
        self.request["request_id"] = key()
        self.post(self.member, self.pulls, **self.request)
        self.detail = self.pulls + "/2"
        self.decide(client=self.owner)
        self.assertEqual(self.review()["decisions"][0]["actor"], "lab")
        self.repo_row.owner.is_active = False
        self.repo_row.owner.save()
        self.assertEqual(self.review(self.member)["decisions"], [])
        self.repo_row.owner.is_active = True
        self.repo_row.owner.save()
        for scope in ("read", "write"):
            secret = "a" * 42 + scope[0]
            user = self.repo_row.owner
            token = Token.objects.create(
                user=user,
                repo=self.repo_row,
                scope=scope,
                digest=digest(secret),
                issuance=Issuance.objects.create(user=user, identifier=key()),
            )
            client = Client(HTTP_HOST="127.0.0.1:8000", HTTP_AUTHORIZATION="Bearer " + secret)
            self.assertEqual(self.review(client)["can_decide"], scope == "write")
            self.error(client.get(self.policy_url), 403, "forbidden")
            self.error(
                self.post(
                    client,
                    self.detail + "/checks",
                    request_id=key(),
                    **self.pin,
                    name="tests",
                    status="success",
                ),
                403,
                "forbidden",
            )
            if scope == "read":
                self.error(
                    self.post(
                        client,
                        self.detail + "/decisions",
                        request_id=key(),
                        **self.pin,
                        body="",
                        decision="approve",
                    ),
                    403,
                    "forbidden",
                )
            else:
                pk = self.submit("queue", client=client)
                token.scope = "read"
                token.save()
                self.operate()
                self.assertEqual(self.show(pk)["status"], "blocked")

    def test_policy_validation_audit_and_disabled_version(self):
        self.error(self.member.get(self.policy_url), 403, "forbidden")
        self.assertEqual(
            self.owner.get(self.policy_url + "?branch=topic").json(), EXAMPLES["unprotected"]
        )
        for change in (
            dict(branch="../HEAD"),
            dict(branch="ü" * 128),
            dict(approvals="11"),
            dict(checks="one,one"),
            dict(checks="a,"),
            dict(protected="false"),
            dict(version="00"),
            dict(queue_only="1"),
        ):
            self.error(
                self.post(self.owner, self.policy_url, request_id=key(), **(self.rule | change)),
                400,
                "invalid_input",
            )
        self.error(
            self.post(
                self.owner, self.policy_url, request_id=key(), **(self.rule | dict(branch="gone"))
            ),
            404,
            "ref_not_found",
        )
        self.write(self.policy_url, **(self.rule | dict(checks="zzz,aaa")))
        self.error(
            self.post(self.owner, self.policy_url, request_id=key(), **self.rule),
            409,
            "policy_changed",
        )
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        self.assertEqual(
            self.owner.get(self.policy_url).json()["items"][0]["checks"], ["aaa", "zzz"]
        )
        self.write(
            self.policy_url,
            **(self.rule | dict(version="1", protected="false", approvals="0", checks="")),
        )
        self.assertEqual(self.owner.get(self.policy_url).json()["items"], [])
        self.assertEqual(self.owner.get(self.policy_url + "?branch=main").json()["version"], 2)
        self.assertEqual(Audit.objects.filter(action="Change merge policy").count(), 2)

    def test_close_reopen_replay_and_legacy_projects(self):
        self.decide()
        self.check()
        pk = self.submit("queue")
        request_id = key()
        self.write(self.detail + "/state", generation="1", state="closed", request_id=request_id)
        self.assertEqual(self.show(pk)["status"], "cancelled")
        self.assertEqual(self.review()["blockers"], ["closed"])
        self.assertEqual(self.create()["state"], "open")
        self.assertEqual(self.owner.get(self.detail).json()["state"], "closed")
        self.assertEqual(self.owner.get(self.pulls).json()["items"][0]["state"], "closed")
        project = self.repo_row.project_set.create(name="Board")
        project.card_set.create(pull=self.pull, column="planned")
        for path in (self.url + f"/projects/{project.pk}", self.url + "/project-targets?kind=pull"):
            suffix = "&" if "?" in path else "?"
            self.assertEqual(self.owner.get(path).json()["items"][0]["state"], "open")
            self.assertEqual(
                self.owner.get(path + suffix + "lifecycle=1").json()["items"][0]["state"], "closed"
            )
            for query in ("lifecycle=0", "lifecycle=1&lifecycle=1", "another=1"):
                self.error(self.owner.get(path + suffix + query), 400, "invalid_input")
        self.write(self.detail + "/state", generation="1", state="open")
        self.write(self.detail + "/state", generation="1", state="closed", request_id=request_id)
        self.assertEqual(self.review()["generation"], 2)
        self.assertEqual(self.review()["decisions"], [])
        self.assertEqual(self.review()["checks"], [])
        self.error(
            self.post(
                self.owner, self.detail + "/merge", request_id=key(), method="merge", **self.pin
            ),
            409,
            "state_changed",
        )
        git(self.bare, "update-ref", "-d", "refs/heads/fix/http")
        self.assertEqual(self.review()["blockers"], ["comparison_unavailable"])
        self.write(self.detail + "/state", generation="2", state="closed")

    def test_exact_merge_replay_and_historical_proof(self):
        request_id = key()
        pk = self.submit(request_id=request_id)
        data = self.show(pk)
        self.assertEqual(data["status"], "merged", data)
        result = data["result"]
        candidate = git(self.bare, "rev-parse", "main")
        self.assertEqual(
            result,
            dict(
                verified=True,
                reachable=True,
                parents=[self.base, self.head],
                oid=candidate,
                tree=git(self.work, "rev-parse", "HEAD^{tree}"),
            ),
        )
        self.assertEqual(
            git(self.bare, "show", "-s", "--format=%P", candidate), f"{self.base} {self.head}"
        )
        self.assertEqual(self.submit(request_id=request_id), pk)
        self.assertEqual(self.review()["blockers"], ["merged"])
        self.assertNotIn("result", self.owner.get(self.attempts).json()["items"][0])
        git(self.bare, "update-ref", "refs/heads/main", self.base)
        self.assertFalse(self.show(pk)["result"]["reachable"])
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        self.assertIsNone(self.show(pk)["result"]["reachable"])
        git(self.bare, "update-ref", "-d", f"refs/git-platform/merges/{pk}/source")
        self.assertEqual(self.show(pk)["result"], dict(result, verified=False, reachable=None))

    def test_squash_queue_fifo_and_stale(self):
        self.write(
            self.policy_url, **(self.rule | dict(queue_only="true", approvals="0", checks=""))
        )
        self.error(
            self.post(
                self.owner, self.detail + "/merge", request_id=key(), method="merge", **self.pin
            ),
            409,
            "merge_blocked",
        )
        pk = self.submit("queue", "squash")
        self.request["request_id"] = key()
        self.create()
        self.detail = self.pulls + "/2"
        self.assertEqual(self.review()["blockers"], ["queue_only", "queue_waiting"])
        second = self.submit("queue", "squash")
        self.operate(limit=1)
        self.assertEqual(self.show(second)["status"], "waiting")
        self.assertEqual(self.show(pk)["result"]["parents"], [self.base])
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", "main"), self.base)
        self.operate()
        self.assertEqual(self.show(second)["status"], "stale")
        git(self.bare, "update-ref", "-d", "refs/heads/fix/http")
        self.assertEqual(
            git(self.bare, "rev-parse", f"refs/git-platform/merges/{pk}/source"), self.head
        )
        self.assertTrue(self.show(pk)["result"]["verified"])

    def test_conflict_and_revision_changes(self):
        git(self.work, "switch", "main")
        self.file.write_text("first\nconflict\nlast\n")
        new = self.push()
        self.error(
            self.post(
                self.owner, self.detail + "/merge", request_id=key(), method="merge", **self.pin
            ),
            409,
            "revision_changed",
        )
        self.pin["base_oid"] = new
        self.assertEqual(self.show(self.submit())["status"], "conflict")
        self.assertEqual(git(self.bare, "rev-parse", "main"), new)
        self.assertEqual(git(self.bare, "for-each-ref", "refs/git-platform"), "")

    def test_review_history_and_policy_checks_are_guarded_in_sql(self):
        self.decide()
        self.check()
        self.write(self.policy_url, **self.rule)
        with connection.cursor() as cursor:
            for table in ("decision", "checkreport"):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(f"DELETE FROM hosting_{table}")
            for value in [
                5,
                None,
                {},
                [None],
                ["Tests"],
                ["a", "a"],
                ["bad.name"],
                ["-bad"],
                ["x" * 33],
                [str(i) for i in range(17)],
            ]:
                with (
                    self.subTest(value=value),
                    self.assertRaises(IntegrityError),
                    transaction.atomic(),
                ):
                    cursor.execute("UPDATE hosting_mergepolicy SET checks=%s", [json.dumps(value)])
        self.assertEqual(self.review()["blockers"], [])

    def test_sql_finishes_the_matching_pull_with_the_attempt(self):
        pk = self.submit("queue")
        row = MergeAttempt.objects.filter(pk=pk)
        row.update(status="publishing", candidate_oid="a" * 40, tree_oid="b" * 40)
        row.update(status="merged")
        self.assertEqual(self.review()["state"], "merged")
        self.assertFalse(self.show(pk)["result"]["verified"])

    def test_clean_rename_carries_head_edit_to_new_base_path(self):
        git(self.work, "switch", "main")
        git(self.work, "mv", "notes.txt", "renamed.txt")
        self.pin["base_oid"] = self.push()
        result = self.show(self.submit(method="squash"))
        self.assertEqual(result["status"], "merged")
        self.assertEqual(git(self.bare, "show", "main:renamed.txt"), "first\nafter\nlast")
        self.assertEqual(git(self.bare, "ls-tree", "main", "notes.txt"), "")

    def test_inexact_renames_above_default_diff_limit_keep_both_edits(self):
        git(self.work, "switch", "main")
        for i in range(1001):
            (self.work / f"old{i}").write_text(
                "first\n" + "".join(f"file {i} row {n}\n" for n in range(16)) + "last\n"
            )
        self.push()
        git(self.work, "switch", "-c", "other")
        path = self.work / "old0"
        path.write_text(path.read_text().replace("last", "head"))
        self.pin["head_oid"] = self.push()
        git(self.work, "switch", "main")
        for i in range(1001):
            path = (self.work / f"old{i}").rename(self.work / f"new{i}")
            path.write_text(path.read_text().replace("first", "base"))
        self.pin["base_oid"] = self.push()
        self.request.update(request_id=key(), head="other")
        self.create()
        self.detail = self.pulls + "/2"
        self.assertEqual(self.show(self.submit())["status"], "merged")
        text = git(self.bare, "show", "main:new0").splitlines()
        self.assertEqual((text[0], text[-1]), ("base", "head"))
        self.assertEqual(git(self.bare, "ls-tree", "main", "old0"), "")

    def test_database_identity_guards(self):
        for sql in (
            "UPDATE hosting_pull SET head='other'",
            "UPDATE hosting_pull SET base='other'",
            "UPDATE hosting_pull SET number=10",
            "INSERT OR REPLACE INTO hosting_pull SELECT * FROM hosting_pull",
            "INSERT OR REPLACE INTO hosting_pulllifecycle SELECT * FROM hosting_pulllifecycle",
            "DELETE FROM hosting_pulllifecycle",
            "UPDATE hosting_pulllifecycle SET pull_id=7",
            "UPDATE hosting_pulllifecycle SET state='merged'",
        ):
            with (
                self.subTest(sql=sql),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(sql)
        self.submit("queue")
        for update in (
            dict(session_digest="a" * 64),
            dict(token_id=None),
            dict(source_ref="refs/heads/main"),
            dict(status="publishing"),
            dict(status="merged"),
            dict(method="fast_forward"),
        ):
            with (
                self.subTest(update=update),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                MergeAttempt.objects.update(**update)
        self.assertEqual(PullLifecycle.objects.get().state, "open")

    def test_merge_independent_edits_executable_deletion_and_large_summary(self):
        git(self.work, "switch", "main")
        self.file.write_text("one\ntwo\nthree\nfour\nfive\nsix\n")
        (self.work / "remove").write_text("delete")
        self.push()
        git(self.work, "switch", "-c", "side")
        self.file.write_text("ONE\ntwo\nthree\nfour\nfive\nsix\n")
        (self.work / "remove").unlink()
        script = self.work / "run"
        script.write_text("#!/bin/sh\ntrue\n")
        script.chmod(0o755)
        self.pin["head_oid"] = self.push()
        git(self.work, "switch", "main")
        self.file.write_text("one\ntwo\nthree\nfour\nfive\nSIX\n")
        (self.work / "keep").write_text("base")
        self.pin["base_oid"] = self.push()
        self.request.update(request_id=key(), head="side")
        self.create()
        self.detail = self.pulls + "/2"
        git(self.work, "switch", "side")
        for n in range(501):
            (self.work / f"entry{n}").touch()
        self.pin["head_oid"] = self.push()
        self.error(self.owner.get(self.detail + "/files"), 413, "limit_exceeded")
        self.assertEqual(self.review()["blockers"], [])
        pk = self.submit()
        result = self.show(pk)["result"]
        self.assertTrue(result["verified"])
        self.assertEqual(
            git(self.bare, "show", "main:notes.txt"), "ONE\ntwo\nthree\nfour\nfive\nSIX"
        )
        self.assertEqual(git(self.bare, "show", "main:keep"), "base")
        self.assertTrue(git(self.bare, "ls-tree", "main", "run").startswith("100755 "))
        self.assertEqual(git(self.bare, "ls-tree", "main", "remove"), "")
        self.assertEqual(len(git(self.bare, "ls-tree", "main").splitlines()), 504)

    def test_empty_change_and_superseded_pair(self):
        self.decide("request_changes")
        git(self.bare, "update-ref", "refs/heads/fix/http", self.base)
        self.assertEqual(self.review()["blockers"], ["empty_change"])
        self.assertEqual(self.review()["decisions"], [])
        self.error(
            self.post(
                self.owner,
                self.detail + "/merge",
                request_id=key(),
                generation="1",
                base_oid=self.base,
                head_oid=self.base,
                method="merge",
            ),
            409,
            "merge_blocked",
        )

    def test_check_history_paging_and_pair_limits(self):
        from hosting.models import CheckReport

        CheckReport.objects.bulk_create(
            [
                CheckReport(
                    pull=self.pull,
                    actor=self.pull.author,
                    name=f"test{n}",
                    status="pending",
                    generation=1,
                    **self.tips,
                )
                for n in range(100)
            ]
        )
        self.error(
            self.post(
                self.owner,
                self.detail + "/checks",
                **self.pin,
                name="extra",
                status="success",
                request_id=key(),
            ),
            413,
            "limit_exceeded",
        )
        self.write(self.detail + "/checks", **self.pin, name="test0", status="success")
        summary = self.review()
        self.assertEqual(len(summary["checks"]), 100)
        self.assertEqual(summary["checks"][0]["status"], "success")
        page = self.owner.get(self.detail + "/checks").json()
        self.assertEqual(page["next"], 52)
        self.assertEqual(len(page["items"]), 50)
        self.assertEqual(
            self.owner.get(self.detail + "/checks?before=52").json()["items"][0]["id"], 51
        )
