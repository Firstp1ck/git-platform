"""`gp actions run cancel|rerun` against real Actions cancel and rerun receipts.

Requests carry exactly the bodies the CLI sends. A launched job is cancelled mid-step, so the
receipt records an attempt that is still stopping; the run is then rerun for failed jobs, for
selected keys (including a nested call key) and in full. The CLI's validator has to accept each
saved receipt for the operation and selection that produced it and refuse it for any other, a
replay has to return the stored receipt without another attempt, and the shared examples have to
match once database IDs, times, commits and digests are replaced.
"""

import copy
import itertools
import json
from argparse import Namespace

from django.test import override_settings

from hosting.models import ActionAttempt, ActionJob, ActionRun, ActionStep, Receipt

from . import test_actions_cli_runs as runs
from . import test_actions_m5 as m5
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_actions_m5_calls import SIMPLE, caller
from .test_landing import LandingCase
from .test_reviews import key

PATH = runs.PATH
WORKFLOW = runs.WORKFLOW
OUTPUT_VALUE = runs.OUTPUT_VALUE
CALLS = {
    ".github/workflows/main.yml": caller(
        "  first:\n    uses: ./.github/workflows/simple.yml\n",
        extra_jobs=(
            "  after:\n    needs: first\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo after\n"
        ),
    ),
    ".github/workflows/simple.yml": SIMPLE,
}


class RunControlCliTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()
        self.scopes = (f"sc-{n}" for n in itertools.count())
        self.cli = cli_validator()

    # Borrowed through the module so the read tests are not collected a second time here.
    drain = runs.RunReadCliTests.drain
    read = runs.RunReadCliTests.read
    started = runs.RunReadCliTests.started
    normalized = runs.RunReadCliTests.normalized

    def send(self, run_id, verb, body=None, client=None, request_id=None):
        """POST the body the CLI sends: request_id, plus failed or jobs for a rerun."""
        payload = {"request_id": request_id or key(), **(body or {})}
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            response = (client or self.member).post(
                f"{self.actions_url}/runs/{run_id}/{verb}",
                json.dumps(payload),
                content_type="application/json",
            )
        return payload, response

    def ok(self, run_id, verb, body=None, client=None, request_id=None):
        payload, response = self.send(run_id, verb, body, client, request_id)
        self.assertEqual(response.status_code, 200, response.content)
        return payload, response.json()

    def refused(self, run_id, verb, body, status, code, client=None):
        before = ActionAttempt.objects.count()
        _, response = self.send(run_id, verb, body, client)
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()["code"], code)
        self.assertEqual(ActionAttempt.objects.count(), before)
        return response.json()

    def namespace(self, verb, run_id, body=None, request_id=None, identity=None):
        body = body or {}
        return Namespace(
            action=f"actions_run_{verb}",
            id=self.repo_row.pk,
            run=run_id,
            failed=body.get("failed", False),
            jobs=body.get("jobs"),
            request_id=request_id,
            account=None,
            anonymous=False,
            identity=identity,
        )

    def accepted(self, args, data):
        self.assertTrue(self.cli.validate(args, data), json.dumps(data, indent=1)[:4000])
        output = self.cli.human(args, data)
        self.assertTrue(output.isprintable() or "\n" in output)
        self.assertNotIn(OUTPUT_VALUE, output)
        return output

    def rejects(self, args, data):
        self.assertFalse(self.cli.validate(args, data))

    def attempt_count(self, run_id):
        return ActionAttempt.objects.filter(run_id=run_id).count()

    def step(self, claimed, scope, sequence, kind, payload):
        cid = claimed["claim_id"]
        response = self.sup_post(
            self.token,
            f"/api/v1/actions/supervisor/claims/{cid}/observe",
            {
                "sequence": sequence,
                "message_id": f"{cid}-{sequence}",
                "kind": kind,
                "job_digest": claimed["job_digest"],
                "machine_id": "m-durable",
                "scope_id": scope,
                "payload": payload,
            },
        )
        self.assertEqual(response.status_code, 200, response.content)

    def launch(self):
        """Claim the first ready job and start its first step; return (claimed, scope)."""
        scope = next(self.scopes)
        with override_settings(ACTIONS_ENABLED=True):
            claimed = self.poll(self.token, scope)
            cid = claimed["claim_id"]
            permit = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{cid}/permit",
                {"message_id": f"{cid}-p"},
            )
            self.assertEqual(permit.status_code, 200, permit.content)
            self.step(claimed, scope, 1, "launch_ack", {"permit_id": permit.json()["permit_id"]})
            self.step(claimed, scope, 2, "step_start", {"ordinal": 1, "phase": "main"})
        return claimed, scope

    def finish(self, claimed, scope):
        proof = {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            self.step(claimed, scope, 3, "cleanup_proof", proof)
            self.step(claimed, scope, 4, "complete", {})

    def stored(self):
        return (
            list(ActionRun.objects.order_by("pk").values()),
            list(ActionAttempt.objects.order_by("pk").values()),
            list(ActionJob.objects.order_by("pk").values()),
            list(ActionStep.objects.order_by("pk").values()),
        )

    def test_cancel_and_reruns_match_receipts_replays_and_examples(self):
        commit, policy, dispatched = self.started()
        run_id = dispatched["id"]

        # A launched job is asked to stop; the receipt is recorded while it still cleans up.
        claimed, scope = self.launch()
        cancel_body, cancelling = self.ok(run_id, "cancel")
        self.assertEqual(cancel_body.keys(), {"request_id"})
        latest = cancelling["latest_attempt"]
        self.assertEqual((latest["attempt_number"], latest["status"]), (1, "cancelling"))
        build = next(row for row in latest["jobs"] if row["job_id"] == "build")
        self.assertEqual((build["status"], build["cancel_requested"]), ("cancelling", True))
        args = self.namespace("cancel", run_id)
        output = self.accepted(args, cancelling)
        self.assertIn("Cancellation requested for run", output)
        self.assertIn("still stopping or cleaning up", output)
        self.assertIn("not proof that work has stopped", output)
        # The validator refuses another run's receipt and a cancel that left a job unmarked.
        self.rejects(self.namespace("cancel", run_id + 1), cancelling)
        broken = copy.deepcopy(cancelling)
        next(r for r in broken["latest_attempt"]["jobs"] if r["job_id"] == "build")[
            "cancel_requested"
        ] = False
        self.rejects(args, broken)
        self.rejects(self.namespace("rerun", run_id), cancelling)

        self.finish(claimed, scope)
        self.assertEqual(ActionAttempt.objects.get(run_id=run_id).status, "cancelled")
        # A second cancel is refused; replaying the first returns the receipt saved while the
        # job was still stopping, even though the attempt has finished since.
        finished = self.refused(run_id, "cancel", None, 409, "actions_run_finished")
        replay = self.ok(run_id, "cancel", request_id=cancel_body["request_id"])[1]
        self.assertEqual(replay, cancelling)
        self.assertEqual(self.attempt_count(run_id), 1)
        self.assertIn(
            "returns the receipt saved then",
            self.accepted(self.namespace("cancel", run_id, request_id="r"), replay),
        )

        # The owner reruns failed and cancelled jobs; only the skipped job is copied.
        failed_body, reran = self.ok(run_id, "rerun", {"failed": True}, client=self.owner)
        latest = reran["latest_attempt"]
        self.assertEqual(
            (latest["attempt_number"], latest["status"], latest["reason"]),
            (2, "waiting", "rerun_queued"),
        )
        self.assertEqual((latest["actor"], latest["triggering_actor"]), ("alex", "lab"))
        self.assertEqual(
            [(r["job_id"], r["status"], r["reused_from"] is not None) for r in latest["jobs"]],
            [("skipped", "skipped", True)],
        )
        failed_args = self.namespace("rerun", run_id, {"failed": True}, identity={"user": "lab"})
        output = self.accepted(failed_args, reran)
        self.assertIn("Rerun admitted for run", output)
        self.assertIn("requested by lab; acts for alex", output)
        self.assertIn("Reused 1 finished rows", output)
        # Wrong account, a whole-run or a job selection that covers a reused row are refused.
        self.rejects(
            self.namespace("rerun", run_id, {"failed": True}, identity={"user": "alex"}), reran
        )
        self.rejects(self.namespace("rerun", run_id), reran)
        self.rejects(self.namespace("rerun", run_id, {"jobs": ["skipped"]}), reran)
        self.rejects(self.namespace("cancel", run_id), reran)
        self.refused(run_id, "rerun", None, 409, "actions_run_active", client=self.owner)

        # The rerun's first matrix cell fails; fail-fast cancels the other.
        self.assertEqual(self.drain(fail={"test"}), ["build", "test"])
        self.assertEqual(ActionAttempt.objects.filter(run_id=run_id).latest("pk").status, "failed")
        self.rejects(self.namespace("cancel", run_id), self.read(f"runs/{run_id}"))

        # Selected keys: test reruns with every cell; build and skipped are reused.
        jobs_body, selected = self.ok(run_id, "rerun", {"jobs": ["test"]})
        self.assertEqual(jobs_body.keys(), {"request_id", "jobs"})
        latest = selected["latest_attempt"]
        self.assertEqual(latest["attempt_number"], 3)
        self.assertEqual(sorted(r["job_id"] for r in latest["jobs"]), ["build", "skipped"])
        jobs_args = self.namespace("rerun", run_id, {"jobs": ["test"]}, identity={"user": "alex"})
        self.accepted(jobs_args, selected)
        self.rejects(self.namespace("rerun", run_id, {"jobs": ["build"]}), selected)
        # Replay with the same keys returns the stored receipt and adds no attempt.
        before = self.stored()
        again = self.ok(run_id, "rerun", {"jobs": ["test"]}, request_id=jobs_body["request_id"])[1]
        self.assertEqual(again, selected)
        self.assertEqual(self.stored(), before)
        self.assertEqual(self.attempt_count(run_id), 3)
        # Keys in another order, or another selection, under the same ID are a conflict.
        for body in ({"jobs": ["test", "build"]}, {"failed": True}, {}):
            with self.subTest(body=body):
                _, response = self.send(run_id, "rerun", body, request_id=jobs_body["request_id"])
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json(), EXAMPLES["request_id_conflict"])
        self.assertEqual(self.attempt_count(run_id), 3)

        self.assertEqual(self.drain(), ["test", "test"])
        self.rejects(self.namespace("cancel", run_id), self.read(f"runs/{run_id}"))
        self.refused(run_id, "rerun", {"failed": True}, 409, "actions_rerun_nothing_failed")
        unknown = self.refused(
            run_id, "rerun", {"jobs": ["nope"]}, 400, "actions_rerun_unknown_job"
        )

        # A whole-run rerun copies nothing.
        full_body, full = self.ok(run_id, "rerun")
        self.assertEqual(full_body.keys(), {"request_id"})
        self.assertEqual(full["latest_attempt"]["jobs"], [])
        full_args = self.namespace("rerun", run_id)
        output = self.accepted(full_args, full)
        self.assertIn("Reused none: every job runs again.", output)
        # A receipt that reused rows cannot answer a whole-run request.
        self.rejects(full_args, selected)
        self.assertEqual(self.attempt_count(run_id), 4)
        self.assertEqual(
            [a["status"] for a in full["attempts"]], ["waiting", "succeeded", "failed", "cancelled"]
        )
        # Every operation saved exactly one receipt under its request ID.
        saved = Receipt.objects.filter(
            request_id__in=[
                cancel_body["request_id"],
                failed_body["request_id"],
                jobs_body["request_id"],
                full_body["request_id"],
            ]
        )
        self.assertEqual(saved.count(), 4)
        for row in saved:
            self.assertTrue(row.endpoint.endswith(("/cancel", "/rerun")))

        normalized = self.normalized([cancelling, reran, selected, full], commit, policy)
        self.assertEqual(
            normalized,
            [
                EXAMPLES["run_cancelling"],
                EXAMPLES["run_reran_failed"],
                EXAMPLES["run_reran_jobs"],
                EXAMPLES["run_reran_full"],
            ],
        )
        self.assertEqual(
            dict(cancel_body, request_id=EXAMPLES["run_cancel_request"]["request_id"]),
            EXAMPLES["run_cancel_request"],
        )
        self.assertEqual(
            dict(failed_body, request_id=EXAMPLES["rerun_failed_request"]["request_id"]),
            EXAMPLES["rerun_failed_request"],
        )
        self.assertEqual(
            dict(jobs_body, request_id=EXAMPLES["rerun_jobs_request"]["request_id"]),
            EXAMPLES["rerun_jobs_request"],
        )
        self.assertEqual(finished, EXAMPLES["run_finished"])
        self.assertEqual(unknown, EXAMPLES["rerun_unknown_job"])
        # The normalized examples still pass the CLI checks for their own selection.
        examples = EXAMPLES["run_cancelling"]["id"]
        self.assertTrue(
            self.cli.validate(self.namespace("cancel", examples), EXAMPLES["run_cancelling"])
        )
        for name, body in (
            ("run_reran_failed", {"failed": True}),
            ("run_reran_jobs", {"jobs": ["test"]}),
            ("run_reran_full", None),
        ):
            with self.subTest(example=name):
                self.assertTrue(
                    self.cli.validate(self.namespace("rerun", examples, body), EXAMPLES[name])
                )

    def test_nested_call_keys_select_the_call_members(self):
        commit = self.commit_files(CALLS, "add calls")
        policy = self.approve(".github/workflows/main.yml", commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            response = self.dispatch(policy["id"], ref=commit)
        run_id = response.json()["id"]
        self.drain()
        _, receipt = self.ok(run_id, "rerun", {"jobs": ["first/second"]})
        reused = sorted(r["job_id"] for r in receipt["latest_attempt"]["jobs"])
        self.assertEqual(reused, ["first/only"])
        self.accepted(self.namespace("rerun", run_id, {"jobs": ["first/second"]}), receipt)
        # The call key covers first/only, so a receipt reusing it does not match that selection.
        self.rejects(self.namespace("rerun", run_id, {"jobs": ["first"]}), receipt)
        self.drain()
        _, whole = self.ok(run_id, "rerun", {"jobs": ["first"]})
        self.assertEqual(whole["latest_attempt"]["jobs"], [])
        self.accepted(self.namespace("rerun", run_id, {"jobs": ["first"]}), whole)

    def test_refusals_and_native_isolation(self):
        _commit, _policy, dispatched = self.started()
        run_id = dispatched["id"]
        # A dispatched attempt that has not finished cannot be rerun, and a reader cannot write.
        self.refused(run_id, "rerun", None, 409, "actions_run_active")
        missing = self.refused(run_id + 1000, "cancel", None, 404, "not_found")
        self.assertEqual(missing, EXAMPLES["not_found"])
        # Cancelling a waiting attempt ends its jobs at once, but the receipt is saved before the
        # graph advances: the dependent template is not settled yet, so the attempt still waits.
        _, receipt = self.ok(run_id, "cancel")
        latest = receipt["latest_attempt"]
        self.assertEqual(latest["status"], "waiting")
        self.assertTrue(all(row["status"] in ("cancelled", "skipped") for row in latest["jobs"]))
        self.accepted(self.namespace("cancel", run_id), receipt)
        current = self.member.get(f"{self.actions_url}/runs/{run_id}").json()
        self.assertEqual(current["status"], "cancelled")
        # With execution off the rerun is refused before anything is written.
        response = self.member.post(
            f"{self.actions_url}/runs/{run_id}/rerun",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json(), EXAMPLES["execution_disabled"])
        # The native automation routes never act on an Actions run ID.
        before = self.stored()
        for verb in ("cancel", "rerun"):
            with self.subTest(verb=verb):
                native = self.member.post(
                    f"{self.url}/automation/runs/{run_id}/{verb}",
                    json.dumps({"request_id": key()}),
                    content_type="application/json",
                )
                self.assertEqual(native.status_code, 404, native.content)
        self.assertEqual(self.stored(), before)
