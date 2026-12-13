import json
import os
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from hosting import admission, runner, sandbox, workflows
from hosting.models import (
    Audit,
    DispatchReceipt,
    DispatchToken,
    Repository,
    Run,
    RunLog,
    Token,
    Workflow,
)

from .base import client_for, git
from .test_landing import LandingCase
from .test_reviews import key

EXAMPLES = json.loads((Path(__file__).resolve().parents[3] / "docs/fixtures/runs.json").read_text())


class AutomationCase(LandingCase):
    def setUp(self):
        super().setUp()
        self.auto = self.url + "/automation"
        self.flows = self.auto + "/workflows"
        self.runs = self.auto + "/runs"
        self.definition = EXAMPLES["workflow"]["definition"].copy()

    def publish(self, name="tests", version=0, **changes):
        return self.write(
            self.flows,
            name=name,
            version=str(version),
            definition=json.dumps(self.definition | changes),
        )["id"]

    def dispatch(self, pk, **extra):
        return self.write(
            f"{self.flows}/{pk}/dispatch", self.member, **{"oid": self.base, **extra}
        )["id"]

    def pr(self, pk):
        return self.write(self.detail + "/runs", self.member, workflow_id=str(pk), **self.pin)["id"]

    def data(self, pk):
        return self.member.get(f"{self.runs}/{pk}").json()

    def log(self, pk):
        return self.member.get(f"{self.runs}/{pk}/log").json()

    def process(self, limit=1):
        return self.operate("process_automation", limit=limit)


class WorkflowTests(AutomationCase):
    def test_publication(self):
        pk = self.publish()
        row = self.member.get(f"{self.flows}/{pk}").json()
        self.assertEqual(set(row), set(EXAMPLES["workflow"]))
        self.assertEqual(row["definition"], self.definition)
        self.assertEqual(row["expanded"], self.definition["steps"])
        self.assertEqual(row["version"], 1)
        self.assertTrue(row["next_at"])

    def test_preserve_command_order_across_nested_reuse(self):
        shared = step("print('é')", "shared")
        library = self.publish("library", triggers=[], interval=0, steps=[shared])
        nested = self.publish("nested", triggers=[], interval=0, steps=[{"uses": library}])
        start, end = step("pass", "start"), step("pass", "end")
        pk = self.publish(steps=[start, {"uses": nested}, end])
        row = self.member.get(f"{self.flows}/{pk}").json()
        self.assertEqual(row["expanded"], [start, shared, end])

    def test_waiting(self):
        pk = self.publish()
        run = self.dispatch(pk)
        self.assertEqual(set(self.data(run)), set(EXAMPLES["waiting"]))
        self.assertEqual(self.log(run), EXAMPLES["unpublished_log"])
        self.assertEqual(self.data(self.pr(pk))["ref"], "fix/http")
        with patch.dict(os.environ, GIT_PLATFORM_RUNNER=""), self.assertRaises(CommandError):
            self.process()
        self.write(f"{self.runs}/{run}/cancel")
        self.assertEqual(self.data(run)["status"], "cancelled")
        retry = self.write(f"{self.runs}/{run}/rerun")["id"]
        self.assertEqual(self.data(retry)["retry_of"], run)

    def test_filter_by_long_pull_head(self):
        head = "feature/" + "a" * 180 + "/" + "b" * 90
        git(self.bare, "update-ref", "refs/heads/" + head, self.head)
        self.request.update(head=head, request_id=key())
        self.detail = self.pulls + "/" + str(self.create()["number"])
        run = self.pr(self.publish())
        response = self.member.get(self.runs, {"ref": head})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["id"] for r in response.json()["items"]], [run])
        self.assertEqual(self.member.get(self.runs, {"ref": "a" * 4097}).status_code, 400)

    def test_reuse_disable_is_permanent_for_existing_callers(self):
        first = self.publish("lib", triggers=[], interval=0)
        nested = self.publish("inner", triggers=[], interval=0, steps=[{"uses": first}])
        caller = self.publish(steps=[{"uses": nested}])
        replacement = self.publish("lib", 1, triggers=[], interval=0)
        self.dispatch(caller)
        self.write(f"{self.flows}/{replacement}/disable")
        self.publish("lib", 3, triggers=[], interval=0)
        self.assertFalse(self.owner.get(f"{self.flows}/{caller}").json()["enabled"])
        self.error(
            self.post(
                self.owner, f"{self.flows}/{caller}/dispatch", oid=self.base, request_id=key()
            ),
            409,
            "workflow_disabled",
        )
        self.error(
            self.post(self.owner, f"{self.flows}/{first}/disable", request_id=key()),
            409,
            "workflow_changed",
        )
        self.assertEqual(
            [x["version"] for x in self.owner.get(f"{self.flows}/{first}/history").json()["items"]],
            [4, 3, 2, 1],
        )
        self.assertFalse(self.owner.get(f"{self.flows}/{first}").json()["enabled"])
        with patch.dict(os.environ, GIT_PLATFORM_RUNNER="1"):
            self.process()
        self.assertEqual(Run.objects.get().reason, "workflow_changed")

    def test_validation_and_exact_receipt(self):
        raw = json.dumps(self.definition)

        def validate(text, version="0"):
            return self.post(
                self.owner, self.flows + "/validate", name="tests", version=version, definition=text
            )

        self.assertEqual(validate(raw).json(), EXAMPLES["validated"])
        self.assertFalse(Workflow.objects.exists())
        for text in [
            raw.replace('"interval": 60', '"interval": 5, "interval": 60'),
            raw.replace("60", "true"),
            raw.replace("60", "Infinity"),
            raw.replace("python3", "../python3"),
            raw.replace("python3", "python3\\u0000"),
            raw.replace("30", "false"),
        ]:
            self.error(validate(text), 400, "invalid_input")
        self.error(validate(" " * 16384 + raw), 413, "limit_exceeded")
        self.error(
            validate(json.dumps(self.definition | dict(steps=[step("x" * 513)]))),
            413,
            "limit_exceeded",
        )
        data = dict(name="tests", version="0", request_id=key(), definition=raw)
        pk = self.write(self.flows, **data)
        self.error(validate(raw), 409, "workflow_changed")
        self.assertEqual(self.write(self.flows, **data), pk)
        data["definition"] += " "
        self.error(self.post(self.owner, self.flows, **data), 409, "request_id_conflict")
        data["request_id"] = key().replace("-", "")
        self.error(self.post(self.owner, self.flows, **data), 400, "invalid_input")

    def test_name_and_expansion_caps(self):
        one = self.publish(
            "lib",
            triggers=[],
            interval=0,
            steps=[dict(name="unit", seconds=1, argv=["/usr/bin/true", *["a" * 512] * 17])],
        )
        two = self.publish(
            "lib2",
            triggers=[],
            interval=0,
            steps=[dict(name="unit2", seconds=1, argv=["/usr/bin/true", *["a" * 512] * 17])],
        )
        data = dict(
            name="tests",
            version="0",
            definition=json.dumps(self.definition | dict(steps=[{"uses": one}, {"uses": two}])),
        )
        self.error(self.post(self.owner, self.flows + "/validate", **data), 413, "limit_exceeded")
        for i in range(30):
            self.publish(f"w{i}")
        data["definition"] = json.dumps(self.definition)
        self.error(self.post(self.owner, self.flows + "/validate", **data), 413, "limit_exceeded")
        self.error(
            self.post(self.owner, self.flows, **data, request_id=key()), 413, "limit_exceeded"
        )

    def test_member_gate_and_revalidation(self):
        pk = self.publish()
        run = self.dispatch(pk)
        call_command("revoke", "lab/relay", "alex")
        self.error(self.member.get(self.runs), 404, "repository_not_found")
        Repository.objects.update(visibility="public")
        for url in [
            self.flows,
            self.runs,
            f"{self.runs}/{run}/log",
            self.detail + "/runner-checks",
            f"{self.flows}/9999",
        ]:
            self.error(self.member.get(url), 403, "forbidden")
            self.error(self.client.get(url), 401, "auth_required")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertEqual(self.member.get(self.runs).status_code, 200)
        self.error(
            self.post(self.member, f"{self.runs}/{run}/cancel", request_id=key()), 403, "forbidden"
        )
        self.error(self.member.get(self.auto + "/requirements?branch=main"), 403, "forbidden")
        with patch.dict(os.environ, GIT_PLATFORM_RUNNER="1"):
            self.process()
        self.assertEqual(self.data(run)["reason"], "permission_changed")

    def test_visibility_change_during_observation(self):
        from hosting.publication import Publication

        original = Publication.ref

        def change(work, ref):
            result = original(work, ref)
            Repository.objects.update(visibility="public")
            return result

        pk = self.publish()
        with patch.object(Publication, "ref", change):
            self.error(
                self.post(
                    self.owner, f"{self.flows}/{pk}/dispatch", oid=self.base, request_id=key()
                ),
                503,
                "service_unavailable",
            )
        self.assertFalse(Run.objects.exists())

    def test_dispatch_namespace_and_revocation(self):
        path = "/api/v1/account/dispatch-tokens"
        self.client.force_login(self.repo_row.owner)
        pk = self.publish()
        data = dict(repo_id=str(self.repo_row.pk), workflow_id=str(pk), password="local-test")

        def issue():
            return self.post(self.client, path, **data, issuance_id=key()).json()

        first, second = issue(), issue()
        self.assertEqual(set(first), set(EXAMPLES["created_dispatch_token"]))
        self.error(
            self.post(self.client, path, **data, issuance_id=first["issuance_id"]),
            409,
            "request_id_conflict",
        )
        self.assertEqual(len(self.owner.get(path).json()["items"]), 2)

        def bearer(row):
            return Client(HTTP_HOST="127.0.0.1", HTTP_AUTHORIZATION="Bearer " + row["token"])

        a, b = bearer(first), bearer(second)
        shared = key()
        route = f"{self.flows}/{pk}/dispatch"
        args = dict(oid=self.base, request_id=shared)
        external = self.write(route, a, **args)
        manual = self.write(route, self.owner, **args)
        other = self.write(route, b, **args)
        self.assertEqual(len({external["id"], manual["id"], other["id"]}), 3)
        self.assertEqual(self.write(route, a, **args), external)
        self.error(
            self.post(a, route, oid=self.head, request_id=shared), 409, "request_id_conflict"
        )
        self.error(a.get(self.runs), 401, "invalid_credentials")
        self.error(self.post(a, f"{self.flows}/777/dispatch", **args), 401, "invalid_credentials")
        self.assertEqual(
            self.post(
                self.client, f"{path}/{first['id']}/revoke", password="local-test"
            ).status_code,
            200,
        )
        self.error(self.post(a, route, **args), 401, "invalid_credentials")
        with patch.dict(os.environ, GIT_PLATFORM_RUNNER="1"):
            self.process()
        self.assertEqual(self.data(external["id"])["reason"], "permission_changed")
        self.publish(version=1)
        self.assertEqual(self.write(route, b, **args), other)
        self.error(self.post(b, route, oid=self.base, request_id=key()), 409, "workflow_changed")
        call_command("revoke_token", "lab")
        self.error(self.post(b, route, **args), 401, "invalid_credentials")
        self.assertEqual(DispatchReceipt.objects.count(), 2)
        self.assertEqual(DispatchToken.objects.filter(revoked=True).count(), 2)

    def test_original_session_and_token_are_not_replaced_by_replays(self):
        pk = self.publish()
        self.client.force_login(self.repo_row.owner)
        path = f"{self.flows}/{pk}/dispatch"
        args = dict(oid=self.base, request_id=key())
        result = self.write(path, self.client, **args)
        self.assertEqual(self.write(path, self.owner, **args), result)
        self.client.logout()
        run = self.dispatch(pk, request_id=args["request_id"])
        self.assertEqual(self.write(path, client_for("alex"), **args)["id"], run)
        Token.objects.filter(pk=Run.objects.get(pk=run).token_id).delete()
        with patch.dict(os.environ, GIT_PLATFORM_RUNNER="1"):
            self.process(2)
        self.assertEqual(
            list(Run.objects.values_list("reason", flat=True)), ["permission_changed"] * 2
        )

    def test_scan_missing_ref_reopen_and_no_schedule_backlog(self):
        self.publish()
        with patch.object(workflows, "slot", return_value=123):
            self.assertIn("admitted 3", self.operate("scan_workflows"))
            self.assertIn("admitted 0", self.operate("scan_workflows"))
            git(self.bare, "update-ref", "-d", "refs/heads/main")
            self.operate("scan_workflows")
            git(self.bare, "update-ref", "refs/heads/main", self.base)
            self.assertIn("admitted 2", self.operate("scan_workflows"))
        self.write(self.detail + "/state", state="closed", generation="1")
        self.write(self.detail + "/state", state="open", generation="1")
        with patch.object(workflows, "slot", return_value=300):
            self.assertIn("admitted 2", self.operate("scan_workflows"))
        self.assertEqual(
            list(
                Run.objects.filter(trigger="schedule").order_by("id").values_list("slot", flat=True)
            ),
            [123, 300],
        )
        self.assertEqual(Run.objects.filter(trigger="pull").last().generation, 2)
        self.assertFalse(Run.objects.exclude(authority="automatic").exists())

    def test_full_queue_does_not_consume_the_next_slot(self):
        pk = self.publish()
        flow = Workflow.objects.get(pk=pk)
        for _ in range(64):
            admission.admit(flow, "branch", self.base)
        row = runner.claim(self.repo_row)
        self.write(f"{self.runs}/{row.pk}/cancel")
        self.error(
            self.post(self.owner, f"{self.flows}/{pk}/dispatch", oid=self.base, request_id=key()),
            413,
            "limit_exceeded",
        )
        self.assertIn("admitted 0", self.operate("scan_workflows"))
        self.operate("reconcile_automation")
        self.assertIn("admitted 1", self.operate("scan_workflows"))
        self.write(f"{self.runs}/2/cancel")
        self.assertIn("admitted 1", self.operate("scan_workflows"))
        self.assertEqual(Run.objects.last().trigger, "schedule")
        self.operate("reconcile_automation", cancel_waiting=True)
        self.assertFalse(Run.objects.filter(status="waiting").exists())

    def test_full_queue_preserves_forward_scan_and_unadmitted_tips(self):
        self.publish("first", triggers=["branch"], branch="other", interval=0)
        second = self.publish("second", triggers=["branch"], interval=0)
        with patch("hosting.observations.MAX_PAIRS", 1), patch.object(admission, "QUEUE_LIMIT", 1):

            def scan():
                return self.operate("scan_workflows")

            scan()
            self.assertIn("admitted 1", scan())
            git(self.bare, "update-ref", "refs/heads/other", self.head)
            git(self.bare, "update-ref", "-d", "refs/heads/main")
            scan()
            scan()
            git(self.bare, "update-ref", "refs/heads/main", self.base)
            self.operate("reconcile_automation", cancel_waiting=True)
            self.assertIn("admitted 1", scan())
            self.assertEqual(Run.objects.last().ref, "other")
            self.operate("reconcile_automation", cancel_waiting=True)
            self.assertIn("admitted 1", scan())
            self.assertEqual(Run.objects.filter(workflow_id=second).count(), 2)

    def test_requirements_share_policy_and_newest_admission_wins(self):
        pk = self.publish()
        self.write(self.policy_url, **(self.rule | dict(approvals="0", checks="")))
        requirements = self.auto + "/requirements"
        self.write(requirements, branch="main", version="1", workflows="tests")
        previous = Audit.objects.count()
        self.write(requirements, branch="main", version="2", workflows="tests")
        self.assertEqual(Audit.objects.count(), previous)
        self.assertEqual(
            self.owner.get(requirements + "?branch=main").json(),
            dict(branch="main", version=2, workflows=["tests"]),
        )
        self.error(
            self.post(
                self.owner,
                self.policy_url,
                **(self.rule | dict(approvals="0", checks="", version="2", protected="false")),
                request_id=key(),
            ),
            409,
            "requirements_present",
        )
        self.assertEqual(self.review()["blockers"], ["checks_required"])
        self.error(
            self.post(
                self.owner, self.detail + "/merge", **self.pin, method="merge", request_id=key()
            ),
            409,
            "merge_blocked",
        )

        def passed(run):
            for result in run.steps:
                result.update(status="success", duration_ms=1, exit_code=0)
            runner.finish(run, "success", None)

        first = self.pr(pk)
        row = runner.claim(self.repo_row)
        self.assertEqual(row.pk, first)
        second = self.pr(pk)
        passed(row)
        self.assertEqual(self.review()["blockers"], ["checks_required"])
        self.assertEqual(
            self.owner.get(self.detail + "/runner-checks").json()["items"],
            [dict(name="tests", workflow_id=pk, enabled=True, run_id=second, status="waiting")],
        )
        passed(runner.claim(self.repo_row))
        self.assertEqual(self.review()["blockers"], [])
        attempt = self.submit("queue")
        self.pr(pk)
        self.operate()
        self.assertEqual(self.show(attempt)["status"], "blocked")
        self.write(f"{self.flows}/{pk}/disable")
        self.assertFalse(
            self.owner.get(self.detail + "/runner-checks").json()["items"][0]["enabled"]
        )

    def test_recovery_never_removes_unverified_directory(self):
        pk = self.publish()
        run = self.dispatch(pk)
        with runner.exclusive(self.repo_row):
            with self.assertRaises(CommandError):
                self.operate("reconcile_automation")
            row = runner.claim(self.repo_row)
        path = runner.workspace(row)
        path.mkdir(mode=0o700)
        with self.assertRaises(CommandError):
            self.operate("reconcile_automation")
        self.assertEqual(self.data(run)["status"], "recovery_required")
        self.error(
            self.post(self.owner, f"{self.runs}/{run}/cancel", request_id=key()),
            409,
            "run_unavailable",
        )
        self.assertTrue(path.exists())
        path.rmdir()
        self.operate("reconcile_automation")
        self.operate("reconcile_automation")
        self.assertEqual(self.data(run)["reason"], "interrupted")

    def test_corrupt_pull_head_does_not_forget_previous_observation(self):
        self.publish(triggers=["pull"], interval=0)
        self.assertIn("admitted 1", self.operate("scan_workflows"))
        ref = self.bare / "refs/heads/fix/http"
        original = ref.read_bytes()
        ref.write_bytes(b"invalid\n")
        self.assertIn("pending 1", self.operate("scan_workflows"))
        ref.write_bytes(original)
        self.assertIn("admitted 0", self.operate("scan_workflows"))
        self.assertEqual(Run.objects.count(), 1)

    def test_scan_cursor_advances_after_unavailable_pair(self):
        self.publish("missing", triggers=["branch"], interval=0, branch="gone")
        self.publish("second", triggers=["branch"], interval=0)
        self.publish("third", triggers=["pull"], interval=0)
        with patch("hosting.observations.MAX_PAIRS", 1):
            for count in [0, 1, 1, 0]:
                self.assertIn(f"admitted {count}", self.operate("scan_workflows"))
        self.assertEqual(
            list(Run.objects.order_by("id").values_list("workflow__name", flat=True)),
            ["second", "third"],
        )

    def test_owner_and_scoped_credentials(self):
        from .test_distribution import TOKENS, issue_token, sign_in

        owner = sign_in("lab")
        read = issue_token(owner, "read", TOKENS)
        write = issue_token(owner, "write", TOKENS)
        pk = self.publish()
        route = f"{self.flows}/{pk}/dispatch"
        self.assertEqual(read.get(self.flows).status_code, 200)
        self.error(self.post(read, route, request_id=key(), oid=self.base), 403, "forbidden")
        self.error(
            self.post(write, f"{self.flows}/{pk}/disable", request_id=key()), 403, "forbidden"
        )
        self.error(
            self.post(
                write,
                self.flows + "/validate",
                name="tests",
                version="1",
                definition=json.dumps(self.definition),
            ),
            403,
            "forbidden",
        )
        run = self.write(route, write, oid=self.base)["id"]
        self.assertEqual(Run.objects.get(pk=run).token_scope, "write")
        self.error(self.post(self.member, self.flows, request_id=key()), 403, "forbidden")

    def test_rerun_requires_manual_trigger_and_exact_source(self):
        pk = self.publish(triggers=["branch"], interval=0)
        self.operate("scan_workflows")
        run = Run.objects.get().pk
        self.write(f"{self.runs}/{run}/cancel")
        self.error(
            self.post(self.owner, f"{self.runs}/{run}/rerun", request_id=key()),
            409,
            "run_unavailable",
        )
        self.write(f"{self.flows}/{pk}/disable")
        self.error(
            self.post(self.owner, f"{self.runs}/{run}/rerun", request_id=key()),
            409,
            "workflow_changed",
        )
        pk = self.publish("manual")
        run = self.dispatch(pk)
        self.write(f"{self.runs}/{run}/cancel")
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        self.error(
            self.post(self.owner, f"{self.runs}/{run}/rerun", request_id=key()),
            409,
            "revision_changed",
        )
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        self.error(
            self.post(self.owner, f"{self.runs}/{run}/rerun", request_id=key()),
            404,
            "ref_not_found",
        )

    def test_guards(self):
        pk = self.publish()
        run = self.pr(pk)
        row = Run.objects.get(pk=run)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Workflow.objects.update(enabled=False)
        for changes in [
            dict(oid=self.base),
            dict(authority="automatic"),
            dict(status="success", finished_at=timezone.now()),
            dict(pull=None),
        ]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                Run.objects.update(**changes)
        with self.assertRaises(IntegrityError), transaction.atomic():
            RunLog.objects.create(run=row, chunks=[], truncated=False)
        self.write(f"{self.runs}/{run}/cancel")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Run.objects.update(status="waiting", finished_at=None)

    def test_incomplete_workflows_and_skipped_success_are_rejected(self):
        commands = self.definition["steps"]
        for index, (definition, expansion) in enumerate(
            (
                ({}, [{}]),
                (self.definition, [{}]),
                (dict(self.definition, steps=[]), commands),
                (dict(self.definition, branch="bad\0name"), commands),
                (dict(self.definition, steps=[*commands, step("pass", "extra")]), commands),
            )
        ):
            with (
                self.subTest(definition=definition),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Workflow.objects.create(
                    repo=self.repo_row,
                    author=self.repo_row.owner,
                    name=f"broken-{index}",
                    definition=definition,
                    expanded=expansion,
                    version=1,
                )
        self.pr(self.publish())
        row = runner.claim(self.repo_row)
        with self.assertRaises(IntegrityError), transaction.atomic():
            runner.finish(row, "success", None)

    def test_success_cannot_clear_an_outstanding_launch(self):
        self.dispatch(self.publish())
        row = runner.claim(self.repo_row)
        runner.update(
            row,
            workspace="1:2",
            launch="pending",
            unit=f"gp-{row.claim}-0.scope",
            cgroup="test",
            step_index=0,
        )
        steps = [
            dict(command, status="success", exit_code=0, duration_ms=1) for command in row.steps
        ]
        with self.assertRaises(IntegrityError), transaction.atomic():
            Run.objects.filter(pk=row.pk).update(
                status="success",
                finished_at=timezone.now(),
                steps=steps,
                **dict.fromkeys(runner.LAUNCH),
            )


def step(code, name="one", seconds=5):
    return {"name": name, "argv": ["/usr/bin/python3", "-B", "-c", code], "seconds": seconds}


@unittest.skipUnless(os.environ.get("GIT_PLATFORM_RUNNER") == "1", "requires operator sandbox")
class ExecutionTests(AutomationCase):
    def test_real_execution(self):
        run = self.dispatch(
            self.publish(
                steps=[
                    step(
                        "import os,sys; print(open('notes.txt').read(),flush=True);print('hello',file=sys.stderr);print(sorted(os.environ.items()))"
                    )
                ]
            )
        )
        self.process()
        self.assertEqual(self.data(run)["status"], "success", self.data(run))
        self.assertEqual(
            self.log(run)["chunks"][0]["text"],
            "first\nbefore\nlast\n\nhello\n[('HOME', '/tmp'), ('LANG', 'C.UTF-8'), ('PATH', '/usr/bin')]\n",
        )
        self.assertFalse(list(self.root.glob(".run-*")))

    def test_two_steps_share_output_budget_but_not_scratch(self):
        pk = self.publish(
            steps=[
                step("open('/tmp/test','w').close();print('first')"),
                step(
                    "import os; assert not os.path.exists('/tmp/test'); os.write(2,b'x'*262144)",
                    "two",
                ),
                step("print('skipped')", "three"),
            ]
        )
        run = self.dispatch(pk)
        self.process()
        self.assertEqual(self.data(run)["reason"], "output_limit")
        self.assertEqual(
            [s["status"] for s in self.data(run)["steps"]], ["success", "failed", "skipped"]
        )
        saved = self.log(run)
        self.assertTrue(saved["truncated"])
        self.assertEqual([c["text"] for c in saved["chunks"]], ["first\n", "x" * (262144 - 6)])
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=31)):
            self.assertEqual(self.log(run), EXAMPLES["expired"])
            self.process()
        self.assertFalse(RunLog.objects.exists())

    def test_isolation_and_timeout(self):
        check = """import os,socket,sys
assert os.getcwd()=='/src'
assert not os.path.exists('/src/.git')
assert not os.path.exists('/home')
assert not os.path.exists('/run/user')
assert not os.path.exists('/etc')
assert not os.access('/src',os.W_OK)
assert os.statvfs('/tmp').f_blocks*os.statvfs('/tmp').f_frsize==8388608
assert sys.stdin.read()==''
assert [name for _,name in socket.if_nameindex()]==['lo']
print('confined')
"""
        first = self.dispatch(self.publish(steps=[step(check)]))
        second = self.dispatch(
            self.publish(
                "timeout", steps=[step("import os,time;os.fork(); time.sleep(20)", seconds=1)]
            )
        )
        self.process(2)
        self.assertEqual(self.log(first)["chunks"][0]["text"], "confined\n")
        self.assertEqual(self.data(second)["reason"], "timeout")
        self.assertIsNone(self.data(second)["steps"][0]["exit_code"])
        self.assertFalse(list(self.root.glob(".run-*")))

    def test_source_and_permissions_rechecked_after_cleanup(self):
        pk = self.publish(steps=[step("print('not published')"), step("print('second')", "two")])
        run = self.dispatch(pk)
        real_start = sandbox.start

        def inspect(row, workspace, command):
            if row.step_index == 1:
                self.assertEqual(self.data(run)["steps"][0]["status"], "success")
                self.assertEqual(self.log(run), EXAMPLES["unpublished_log"])
                self.assertFalse(RunLog.objects.exists())
                git(self.bare, "update-ref", "refs/heads/main", self.head)
            return real_start(row, workspace, command)

        with patch.object(sandbox, "start", inspect):
            self.process()
        self.assertEqual(self.data(run)["status"], "stale")
        self.assertFalse(RunLog.objects.exists())
        git(self.bare, "update-ref", "refs/heads/main", self.base)
        run = self.dispatch(pk)
        original = runner.publish

        def revoke(row, *args):
            self.assertFalse(runner.workspace(row).exists())
            call_command("grant", "lab/relay", "alex", "reader")
            original(row, *args)

        with patch.object(runner, "publish", revoke):
            self.process()
        self.assertEqual(self.data(run)["status"], "blocked")
        self.assertFalse(RunLog.objects.exists())

    def test_cancel_during_execution(self):
        pk = self.publish(steps=[step("import time; print('started',flush=True); time.sleep(10)")])
        run = self.dispatch(pk)
        original = sandbox.read

        def cancel(*args):
            data = original(*args)
            if data == b"started\n":
                self.write(f"{self.runs}/{run}/cancel")
                self.assertEqual(self.data(run)["status"], "cancelling")
            return data

        with patch.object(sandbox, "read", cancel):
            self.process()
        self.assertEqual(self.data(run)["status"], "cancelled")
        self.assertFalse(list(self.root.glob(".run-*")))

    def test_export_refuses_symlinks(self):
        (self.work / "link").symlink_to("notes.txt")
        self.pin["head_oid"] = self.push()
        run = self.pr(self.publish())
        self.process()
        self.assertEqual(self.data(run)["reason"], "export")
        self.assertEqual(self.data(run)["steps"][0]["status"], "skipped")

    def test_failed_registration_never_permits_output(self):
        run = self.dispatch(self.publish(steps=[step("print('must not run')")]))
        with patch.object(sandbox, "invocation", side_effect=ValueError):
            self.process()
        self.assertEqual(self.data(run)["reason"], "isolation")
        self.assertFalse(any(chunk["text"] for chunk in self.log(run)["chunks"]))

    def test_invocation_mismatch_leaves_live_scope_alone(self):
        run = self.dispatch(
            self.publish(steps=[step("import time; print('ready',flush=True); time.sleep(.3)")])
        )
        read = sandbox.read
        inspected = []

        def mismatch(*args):
            chunk = read(*args)
            if chunk == b"ready\n":
                row = Run.objects.get(pk=run)
                inspected.append(row.invocation)
                row.invocation = "0" * 32
                with self.assertRaises(sandbox.Uncertain):
                    sandbox.cleanup(row, time.monotonic() + 2)
                self.assertTrue(Path(row.cgroup, "cgroup.procs").read_text().strip())
            return chunk

        with patch.object(sandbox, "read", mismatch):
            self.process()
        self.assertEqual(len(inspected), 1)
        self.assertEqual(self.data(run)["status"], "success")

    def test_reopen_during_execution_discards_log(self):
        pk = self.publish(steps=[step("print('old generation')")])
        run = self.pr(pk)
        original = runner.publish

        def reopen(row, *args):
            self.write(self.detail + "/state", state="closed", generation="1")
            self.write(self.detail + "/state", state="open", generation="1")
            original(row, *args)

        with patch.object(runner, "publish", reopen):
            self.process()
        self.assertEqual(self.data(run)["status"], "stale")
        self.assertFalse(RunLog.objects.exists())
