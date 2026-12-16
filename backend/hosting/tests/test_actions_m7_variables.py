"""M7a: repository variables, their API and the `vars` snapshot each attempt takes."""

import io
import itertools
import json
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from hosting.actions import variables
from hosting.models import (
    ActionAttempt,
    ActionJob,
    ActionSettingsClock,
    ActionVariable,
    Audit,
    Receipt,
    Repository,
)

from . import test_actions_m5 as m5
from . import test_actions_m5_reruns as reruns
from .base import client_for
from .test_landing import LandingCase
from .test_reviews import key

WORKFLOW_PATH = ".github/workflows/vars.yml"
WORKFLOW = """name: Vars
on:
  workflow_dispatch:
jobs:
  gate:
    if: ${{ vars.enabled == 'yes' }}
    runs-on: ubuntu-latest
    steps:
      - run: echo gate
  fan:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        target: ${{ fromJSON(vars.Targets) }}
    steps:
      - if: ${{ vars.GREETING == 'hello' }}
        run: echo ${{ matrix.target }}
      - if: ${{ vars.GREETING != 'hello' }}
        run: echo other
"""


class VariableApiTests(LandingCase):
    def setUp(self):
        super().setUp()
        self.vars_url = self.url + "/actions/variables"

    def clock(self, revision):
        """Set the settings clock, as writes outside the application must."""
        ActionSettingsClock.objects.update_or_create(repo=self.repo_row, defaults={"revision": revision})

    def put(self, name, value, version, client=None, request_id=None):
        return (client or self.owner).post(
            f"{self.vars_url}/{name}",
            json.dumps({"request_id": request_id or key(), "value": value, "version": str(version)}),
            content_type="application/json",
        )

    def remove(self, name, version, client=None):
        return (client or self.owner).post(
            f"{self.vars_url}/{name}/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )

    def test_administrators_create_replace_and_delete_by_version(self):
        created = self.put("deploy_host", "staging.example.test", 0)
        self.assertEqual(created.json(), {"name": "DEPLOY_HOST", "version": 1})
        # Names are case-insensitive: the same variable under another spelling.
        self.error(self.put("Deploy_Host", "other", 0), 409, "actions_variable_conflict")
        replaced = self.put("Deploy_Host", "prod.example.test", 1)
        self.assertEqual(replaced.json(), {"name": "DEPLOY_HOST", "version": 2})
        self.error(self.put("DEPLOY_HOST", "late", 1), 409, "actions_variable_conflict")

        listed = self.member.get(self.vars_url).json()["items"]
        self.assertEqual(
            [(v["name"], v["version"], v["size"], v["updated_by"]) for v in listed],
            [("DEPLOY_HOST", 2, len("prod.example.test"), "lab")],
        )
        self.assertNotIn("value", listed[0])
        detail = self.member.get(f"{self.vars_url}/deploy_host").json()
        self.assertEqual((detail["name"], detail["value"], detail["version"]), ("DEPLOY_HOST", "prod.example.test", 2))

        self.error(self.remove("DEPLOY_HOST", 1), 409, "actions_variable_conflict")
        self.assertEqual(self.remove("deploy_host", 2).json(), {"name": "DEPLOY_HOST", "deleted": True})
        self.assertEqual(self.member.get(self.vars_url).json()["items"], [])
        self.error(self.member.get(f"{self.vars_url}/DEPLOY_HOST"), 404, "not_found")
        self.error(self.remove("DEPLOY_HOST", 2), 409, "actions_variable_conflict")

        # The audit log and the stored receipts name the variable but never hold its value.
        actions = list(Audit.objects.filter(repo=self.repo_row).values_list("action", "subject").order_by("pk"))
        self.assertEqual(
            [a for a in actions if "variable" in a[0]],
            [
                ("Create Actions variable", "DEPLOY_HOST"),
                ("Update Actions variable", "DEPLOY_HOST"),
                ("Delete Actions variable", "DEPLOY_HOST"),
            ],
        )
        for receipt in Receipt.objects.filter(endpoint__startswith=self.vars_url):
            self.assertNotIn("example.test", json.dumps(receipt.response))

    def test_a_deleted_name_never_returns_an_old_version(self):
        # Administrator A reads version 1; B deletes the variable and creates it again.
        self.assertEqual(self.put("DEPLOY_HOST", "a", 0).json()["version"], 1)
        self.assertEqual(self.remove("DEPLOY_HOST", 1).status_code, 200)
        # The delete consumed revision 2, so the new variable starts at 3.
        self.assertEqual(self.put("DEPLOY_HOST", "b", 0).json()["version"], 3)
        # A's version belongs to the deleted variable, so it neither replaces nor deletes B's.
        self.error(self.put("DEPLOY_HOST", "stale", 1), 409, "actions_variable_conflict")
        self.error(self.remove("DEPLOY_HOST", 1), 409, "actions_variable_conflict")
        detail = self.member.get(f"{self.vars_url}/DEPLOY_HOST").json()
        self.assertEqual((detail["value"], detail["version"]), ("b", 3))
        # Versions come from one repository-wide clock, so another name's write moves it too.
        self.assertEqual(self.put("OTHER", "x", 0).json()["version"], 4)
        self.assertEqual(self.put("DEPLOY_HOST", "c", 3).json()["version"], 5)

    def test_a_delete_consumes_a_revision_even_for_rows_written_in_sql(self):
        self.assertEqual(self.put("DEPLOY_HOST", "a", 0).json()["version"], 1)
        self.assertEqual(self.put("DEPLOY_HOST", "b", 1).json()["version"], 2)
        self.assertEqual(self.remove("DEPLOY_HOST", 2).status_code, 200)
        self.assertEqual(ActionSettingsClock.objects.get(repo=self.repo_row).revision, 3)
        now = timezone.now()
        row = dict(repo=self.repo_row, name="DEPLOY_HOST", value="raw", updated_by=self.repo_row.owner, created_at=now, updated_at=now)
        # The deleted row's last version is no longer current, so a direct write cannot reuse it.
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionVariable.objects.create(version=2, **row)
        ActionVariable.objects.create(version=3, **row)
        self.error(self.put("DEPLOY_HOST", "stale", 2), 409, "actions_variable_conflict")
        self.assertEqual(ActionVariable.objects.get(name="DEPLOY_HOST").value, "raw")

    def test_a_repeated_request_replays_its_receipt(self):
        request_id = key()
        first = self.put("TOKENLESS", "one", 0, request_id=request_id)
        again = self.put("TOKENLESS", "one", 0, request_id=request_id)
        self.assertEqual((again.status_code, again.json()), (200, first.json()))
        self.error(self.put("TOKENLESS", "two", 0, request_id=request_id), 409, "request_id_conflict")
        self.assertEqual(ActionVariable.objects.get().version, 1)

    def test_only_administrators_write_and_only_members_read(self):
        self.assertEqual(self.put("SHARED", "v", 0).status_code, 200)
        # alex is a writer: reads, but cannot write or delete.
        self.assertEqual(self.member.get(self.vars_url).status_code, 200)
        self.error(self.put("SHARED", "w", 1, client=self.member), 403, "forbidden")
        self.error(self.remove("SHARED", 1, client=self.member), 403, "forbidden")

        with patch("sys.stdin", io.StringIO("local-test\n")):
            call_command("create_user", "sam", "--password-stdin")
        visitor = client_for("sam")
        self.assertEqual(visitor.get(self.vars_url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.vars_url).status_code, 401)
        Repository.objects.filter(pk=self.repo_row.pk).update(visibility="public")
        # Logs of a public repository are public, but the variable API stays with members.
        self.error(visitor.get(self.vars_url), 403, "forbidden")
        self.error(visitor.get(f"{self.vars_url}/SHARED"), 403, "forbidden")
        self.assertEqual(self.client.get(self.vars_url).status_code, 401)

    def test_names_and_values_follow_githubs_rules(self):
        for name in ("1ST", "GITHUB_SHA", "github_token"):
            self.error(self.put(name, "v", 0), 400, "invalid_input")
        for name in ("has-dash", "dot.ted", "A" * 129):
            self.assertEqual(self.put(name, "v", 0).status_code, 404)
        self.assertEqual(self.put("_PRIVATE", "v", 0).status_code, 200)
        self.assertEqual(self.put("A" * 128, "v", 0).status_code, 200)

        self.error(self.put("EMPTY", "", 0), 400, "invalid_input")
        # 48 KiB counts bytes: 16,384 three-byte characters fit, one more byte does not.
        self.assertEqual(self.put("WIDE", "€" * 16384, 0).status_code, 200)
        self.error(self.put("WIDER", "€" * 16384 + "x", 0), 400, "invalid_input")
        self.error(self.put("NUL", "a\u0000b", 0), 400, "invalid_input")
        for version in ("-1", "01", "x", "1.0"):
            self.error(self.put("SOME", "v", version), 400, "invalid_input")

    def test_a_repository_holds_at_most_500_variables(self):
        now = timezone.now()
        user = self.repo_row.owner
        self.clock(1)
        ActionVariable.objects.bulk_create(
            ActionVariable(
                repo=self.repo_row, name=f"V{n}", value="x", version=1, updated_by=user, created_at=now, updated_at=now
            )
            for n in range(500)
        )
        self.error(self.put("ONE_MORE", "x", 0), 409, "actions_variable_limit")
        self.assertEqual(self.put("V7", "y", 1).status_code, 200)

    def test_sql_guards_hold_the_rules_without_the_application(self):
        now = timezone.now()
        user = self.repo_row.owner

        def insert(**fields):
            row = dict(repo=self.repo_row, name="OK", value="v", version=1, updated_by=user, created_at=now, updated_at=now)
            with transaction.atomic():
                return ActionVariable.objects.create(**{**row, **fields})

        # Without a clock no version is current, so nothing may be written.
        with self.assertRaises(IntegrityError):
            insert()
        self.clock(1)
        for bad in (
            {"name": "lower"},
            {"name": "1ST"},
            {"name": "GITHUB_X"},
            {"name": "HAS-DASH"},
            {"name": ""},
            {"name": "VALID\u0000lower-hyphen"},
            {"value": ""},
            {"value": "€" * 16384 + "x"},
            {"version": 2},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                insert(**bad)
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO hosting_actionvariable (repo_id, name, value, version, updated_by_id, created_at, updated_at)"
                " VALUES (%s, CAST('VALID' AS BLOB), 'v', 1, %s, %s, %s)",
                [self.repo_row.pk, user.pk, now, now],
            )
        row = insert()
        with self.assertRaises(IntegrityError):
            insert()

        def update(**fields):
            with transaction.atomic():
                ActionVariable.objects.filter(pk=row.pk).update(**fields)

        # The version must be the clock's revision, which has not moved yet.
        with self.assertRaises(IntegrityError):
            update(version=2, value="w")
        self.clock(2)
        for bad in (
            {"version": 1, "value": "w"},
            {"version": 3, "value": "w"},
            {"version": 2, "name": "OTHER"},
            {"version": 2, "value": ""},
            {"version": 2, "updated_at": now.replace(year=now.year - 1)},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                update(**bad)
        update(version=2, value="w")
        self.assertEqual(ActionVariable.objects.get(pk=row.pk).value, "w")

        # The clock only rises and is never removed, so an old version cannot become current again.
        clock = ActionSettingsClock.objects.get(repo=self.repo_row)
        for bad in ({"revision": 2}, {"revision": 1}):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                ActionSettingsClock.objects.filter(pk=clock.pk).update(**bad)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionSettingsClock.objects.filter(pk=clock.pk).delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionSettingsClock.objects.create(repo=self.repo_row, revision=9)

    def test_a_run_sees_variables_alphabetically_up_to_256_kib(self):
        now = timezone.now()
        user = self.repo_row.owner
        big = "x" * (48 * 1024)
        names = ["A1", "B2", "C3", "D4", "E5", "F6"]
        self.clock(1)
        ActionVariable.objects.bulk_create(
            ActionVariable(repo=self.repo_row, name=n, value=big, version=1, updated_by=user, created_at=now, updated_at=now)
            for n in [*names, "G7"]
        )
        self.clock(2)
        ActionVariable.objects.filter(name="G7").update(value="small", version=2)
        snapshot = variables.snapshot(self.repo_row)
        # Five 48 KiB values fit in 256 KiB; the sixth passes the limit, and everything after it
        # is left out even if it would fit.
        self.assertEqual(list(snapshot), names[:5])


class VariableRunTests(m5.M5Helpers, LandingCase):
    rerun = reruns.ActionsM5RerunTests.rerun

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({WORKFLOW_PATH: WORKFLOW}, "add vars workflow")
        self.policy = self.approve(WORKFLOW_PATH, self.commit)
        _pool, self.token = self.enroll()
        self.scopes = (f"m7-vars-{n}" for n in itertools.count())

    def set_vars(self, **values):
        for name, value in values.items():
            row = ActionVariable.objects.filter(repo=self.repo_row, name=name).first()
            resp = self.owner.post(
                f"{self.url}/actions/variables/{name}",
                json.dumps({"request_id": key(), "value": value, "version": str(row.version if row else 0)}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200, resp.content)

    def run_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionAttempt.objects.get(run_id=resp.json()["id"])

    def claim_all(self):
        """Run every claimable job. A `fan` cell reports the step its `vars.GREETING` condition
        rules out as skipped, which the control plane accepts only if it reads the same value."""
        claimed = []
        with self.captureOnCommitCallbacks(execute=True):
            while (job := self.poll(self.token, scope := next(self.scopes))) is not None:
                claimed.append(job)
                if job["plan"]["job_id"] != "fan":
                    self.drive(self.token, job, scope)
                    continue
                ran, skipped = (1, 2) if job["plan"]["vars"].get("GREETING") == "hello" else (2, 1)
                main = {"phase": "main"}
                steps = sorted(
                    [
                        (ran, "step_start", {"ordinal": ran, **main}),
                        (ran, "step_end", {"ordinal": ran, **main, "exit_code": 0}),
                        (skipped, "step_skip", {"ordinal": skipped, **main}),
                    ],
                    key=lambda step: step[0],
                )
                responses = self.observe(
                    self.token,
                    job,
                    scope,
                    [
                        *[(kind, payload) for _ordinal, kind, payload in steps],
                        ("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}),
                        ("complete", {}),
                    ],
                )
                self.assertEqual([r.status_code for r in responses], [200] * len(responses), responses[-1].content)
        return claimed

    def test_jobs_read_the_vars_context_of_their_attempt(self):
        self.set_vars(ENABLED="no", GREETING="hello", TARGETS='["a", "b"]')
        first = self.run_once()
        claimed = self.claim_all()
        expected = {"ENABLED": "no", "GREETING": "hello", "TARGETS": '["a", "b"]'}
        self.assertEqual([c["plan"]["vars"] for c in claimed], [expected, expected])
        # `vars.enabled` and `vars.Targets` match the upper-cased names.
        jobs = {(j.job_id, j.matrix_key): j.status for j in ActionJob.objects.filter(attempt=first)}
        self.assertEqual(sorted(jobs.values()), ["skipped", "succeeded", "succeeded"])
        self.assertEqual(jobs[("gate", "")], "skipped")
        # The step conditions the server evaluates read the snapshot too.
        fan = ActionJob.objects.filter(attempt=first, job_id="fan").first()
        self.assertEqual(
            [(s.ordinal, s.status) for s in fan.steps.order_by("ordinal")],
            [(1, "completed"), (2, "skipped")],
        )
        # A row does not store the snapshot; the claim adds it.
        self.assertNotIn("vars", fan.plan)

        # A change applies to the next attempt, and a rerun reads the current values.
        self.set_vars(ENABLED="yes", TARGETS='["c"]')
        second = self.run_once()
        self.assertEqual(
            sorted((c["plan"]["job_id"], c["plan"]["vars"]["TARGETS"]) for c in self.claim_all()),
            [("fan", '["c"]'), ("gate", '["c"]')],
        )
        self.set_vars(GREETING="bye")
        resp = self.rerun(second, jobs=["gate"])
        self.assertEqual(resp.status_code, 200, resp.content)
        third = ActionAttempt.objects.filter(run_id=second.run_id).order_by("-attempt_number").first()
        [rerun_claim] = self.claim_all()
        self.assertEqual((rerun_claim["plan"]["job_id"], rerun_claim["plan"]["vars"]["GREETING"]), ("gate", "bye"))
        self.assertEqual(ActionJob.objects.get(attempt=third, job_id="fan").reused_from_id is not None, True)
