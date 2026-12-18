"""`gp actions workflow dispatch` against real dispatch responses.

Policies are approved through the Node validator and dispatched through the API as the CLI sends
them. The CLI's own validator then has to accept the saved admission, and the shared examples have
to match it once database IDs, times and commits are replaced. No supervisor polls, so nothing
runs.
"""

import json
from argparse import Namespace

from django.core.management import call_command
from django.test import override_settings

from hosting.actions import workers as actions_workers
from hosting.models import ActionAttempt, ActionJob, ActionRun, JobAttempt

from . import test_actions_m1 as m1
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_reviews import key

PATH = ".github/workflows/dispatch.yml"
SKIPPED_PATH = ".github/workflows/skipped.yml"
WORKFLOW = """name: Dispatch inputs
on:
  workflow_dispatch:
    inputs:
      greeting:
        type: string
        required: true
      verbose:
        type: boolean
        default: true
      ratio:
        type: number
      level:
        type: choice
        options: [low, high]
        default: low
      note:
        type: string
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Greet
        run: echo "${{ inputs.greeting }}"
"""
SKIPPED = """name: Skipped
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    if: ${{ false }}
    steps:
      - name: Never
        run: echo never
"""
# The CLI sends exactly these three fields; the example is the wire body it produces.
REQUEST = EXAMPLES["dispatch_request"]
INPUTS = REQUEST["inputs"]
IMAGE_DIGEST = "sha256:" + "a" * 64


class DispatchCliTests(m1.ActionsM1Case):
    def setUp(self):
        super().setUp()
        self.cli = cli_validator()

    def dispatch(self, policy, ref, inputs, request_id=None, client=None):
        return (client or self.member).post(
            f"{self.actions_url}/{policy}/dispatch",
            json.dumps({"ref": ref, "inputs": inputs, "request_id": request_id or key()}),
            content_type="application/json",
        )

    def approved(self, path, files, version=0):
        commit = self.commit_files(files)
        response = self.approve_req(path, ref=commit, version=version)
        self.assertEqual(response.status_code, 200, response.content)
        return commit, response.json()

    def enroll(self):
        actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=IMAGE_DIGEST,
            enabled=True,
            memory_mib=4096,
            scratch_mib=16384,
            job_timeout_seconds=1800,
            setup_timeout_seconds=120,
            cleanup_timeout_seconds=60,
        )

    def accepted(self, policy, commit, inputs, data, identity="alex"):
        args = Namespace(
            action="actions_dispatch",
            id=self.repo_row.pk,
            policy=policy,
            oid=commit,
            inputs=inputs,
            identity={"user": identity},
        )
        self.assertTrue(self.cli.validate(args, data), data)
        output = self.cli.human(args, data)
        self.assertIn(f"at commit {commit}", output)
        return args

    def refused(self, response, status, example, **replace):
        expected = dict(EXAMPLES[example], **replace)
        self.assertEqual((response.status_code, response.json()), (status, expected))

    def test_typed_dispatch_receipt_matches_example_and_replays(self):
        commit, policy = self.approved(PATH, {PATH: WORKFLOW})
        runs = ActionRun.objects.filter(repo=self.repo_row)
        # Execution stays off until the operator enables it.
        self.refused(self.dispatch(policy["id"], commit, INPUTS), 409, "execution_disabled")
        with override_settings(ACTIONS_ENABLED=True):
            self.refused(self.dispatch(policy["id"], commit, INPUTS), 409, "pool_unavailable")
            self.enroll()
            self.refused(
                self.dispatch(policy["id"], commit, dict(INPUTS, verbose="maybe")),
                400,
                "input_type",
            )
            self.refused(
                self.dispatch(policy["id"], commit, dict(INPUTS, verbose=None, extra="x")),
                400,
                "input_unknown",
            )
            self.assertEqual(runs.count(), 0)

            self.assertEqual(REQUEST.keys(), {"ref", "inputs", "request_id"})
            request_id = REQUEST["request_id"]
            first = self.dispatch(policy["id"], commit, INPUTS, request_id)
            self.assertEqual(first.status_code, 200, first.content)
            data = first.json()
            self.accepted(policy["id"], commit, INPUTS, data)
            self.assertEqual(
                data["latest_attempt"]["inputs"],
                {"greeting": "", "level": "high", "note": "", "ratio": 0.5, "verbose": False},
            )
            self.assertIs(data["latest_attempt"]["inputs"]["verbose"], False)
            self.assertEqual(self.normalized(data, policy, commit), EXAMPLES["dispatched"])

            # A lost response: the same request returns the saved admission, no second run.
            replay = self.dispatch(policy["id"], commit, INPUTS, request_id)
            self.assertEqual((replay.status_code, replay.json()), (200, data))
            self.assertEqual(runs.count(), 1)
            self.refused(
                self.dispatch(policy["id"], commit, dict(INPUTS, ratio=0), request_id),
                409,
                "request_id_conflict",
            )
            # A new request ID is a new run by design, with whole numbers stored as integers.
            second = self.dispatch(policy["id"], commit, dict(INPUTS, ratio=0, greeting="0"))
            self.assertEqual(second.status_code, 200, second.content)
            saved = second.json()["latest_attempt"]["inputs"]
            self.assertEqual((saved["ratio"], type(saved["ratio"])), (0, int))
            self.accepted(policy["id"], commit, dict(INPUTS, ratio=0, greeting="0"), second.json())
            self.assertEqual(runs.count(), 2)

            # Admission creates jobs for a worker to claim later; nothing ran here.
            jobs = ActionJob.objects.filter(attempt__run__repo=self.repo_row)
            self.assertEqual(sorted(jobs.values_list("status", flat=True)), ["waiting", "waiting"])
            self.assertFalse(JobAttempt.objects.exists())
            # The receipt predates its jobs; the run detail shows the job rows a receipt can hold.
            current = self.member.get(f"{self.actions_url}/runs/{data['id']}").json()
            jobs = current["latest_attempt"]["jobs"]
            self.assertEqual([row["status"] for row in jobs], ["waiting"])
            self.assertTrue(all(map(self.cli.gp_actions_runs.job, jobs)), jobs)

            # The CLI validator refuses the receipt for a different policy, commit or user.
            for change in (dict(policy=policy["id"] + 1), dict(oid="5" * 40), dict(user="lab")):
                with self.subTest(change=change):
                    user = change.pop("user", "alex")
                    args = Namespace(
                        action="actions_dispatch",
                        id=self.repo_row.pk,
                        policy=policy["id"],
                        oid=commit,
                        inputs=INPUTS,
                        identity={"user": user},
                    )
                    vars(args).update(change)
                    self.assertFalse(self.cli.validate(args, data))

    def test_many_declared_defaults_survive_dispatch_and_replay(self):
        names = [f"opt{i:04}" for i in range(1025)]
        defaults = "".join(f"      {name}: {{type: string, default: ok}}\n" for name in names)
        workflow = SKIPPED.replace("jobs:\n", "    inputs:\n" + defaults + "jobs:\n")
        commit, policy = self.approved(SKIPPED_PATH, {SKIPPED_PATH: workflow})
        with override_settings(ACTIONS_ENABLED=True):
            self.enroll()
            request_id = key()
            response = self.dispatch(policy["id"], commit, {}, request_id)
            self.assertEqual(response.status_code, 200, response.content)
            data = response.json()
            self.assertEqual(data["latest_attempt"]["inputs"], dict.fromkeys(names, "ok"))
            replay = self.dispatch(policy["id"], commit, {}, request_id)
            self.assertEqual(replay.json(), data)
            self.assertEqual(ActionRun.objects.filter(repo=self.repo_row).count(), 1)
        args = self.accepted(policy["id"], commit, {}, data)
        output = self.cli.human(args, data)
        self.assertIn("Inputs 1025: opt0000", output)
        self.assertNotIn("opt1024", output)
        self.assertIn("1005 more", output)

    def test_false_condition_admits_a_run_without_runnable_jobs(self):
        commit, policy = self.approved(SKIPPED_PATH, {SKIPPED_PATH: SKIPPED})
        with override_settings(ACTIONS_ENABLED=True):
            self.enroll()
            response = self.dispatch(policy["id"], commit, {})
            self.assertEqual(response.status_code, 200, response.content)
            data = response.json()
            self.accepted(policy["id"], commit, {}, data)
        self.assertEqual(data["latest_attempt"]["inputs"], {})
        self.assertEqual(data["latest_attempt"]["jobs"], [])
        attempt = ActionAttempt.objects.get(run_id=data["id"])
        # The job graph skipped the only job after admission; no worker was involved.
        self.assertEqual(attempt.status, "succeeded")
        job = attempt.jobs.get()
        self.assertEqual((job.status, job.reason), ("skipped", "condition_false"))
        self.assertFalse(job.claims.exists())
        self.assertEqual(ActionRun.objects.filter(repo=self.repo_row).count(), 1)
        # The same run read later is a valid first attempt in a finished state with a skipped job.
        current = self.member.get(f"{self.actions_url}/runs/{data['id']}").json()
        self.assertEqual(current["status"], "succeeded")
        self.assertEqual(current["latest_attempt"]["jobs"][0]["status"], "skipped")
        self.accepted(policy["id"], commit, {}, current)

    def test_stale_changed_and_unauthorized_dispatches_are_refused(self):
        commit, policy = self.approved(PATH, {PATH: WORKFLOW})
        changed = self.commit_files({PATH: WORKFLOW.replace("Greet", "Greet again")})
        with override_settings(ACTIONS_ENABLED=True):
            self.enroll()
            inputs = {"greeting": "hi"}
            self.refused(self.dispatch(policy["id"], changed, inputs), 409, "approval_mismatch")
            self.refused(self.dispatch(policy["id"], "main", inputs), 409, "approval_mismatch")
            self.refused(self.dispatch(999999, commit, inputs), 404, "not_found")
            self.assertEqual(
                self.client.post(
                    f"{self.actions_url}/{policy['id']}/dispatch",
                    json.dumps({"ref": commit, "inputs": {}, "request_id": key()}),
                    content_type="application/json",
                ).status_code,
                401,
            )
            # Digests stay local; the server refuses any field beyond the three it defines.
            extra = self.member.post(
                f"{self.actions_url}/{policy['id']}/dispatch",
                json.dumps({"ref": commit, "inputs": {}, "request_id": key(), "sha256": "0" * 64}),
                content_type="application/json",
            )
            self.assertEqual(extra.status_code, 400)

            _second, newer = self.approved(PATH, {PATH: WORKFLOW + "\n"}, version=1)
            self.refused(self.dispatch(policy["id"], commit, inputs), 409, "policy_changed")
            disabled = self.owner.post(
                f"{self.actions_url}/{newer['id']}/disable",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            ).json()
            self.refused(self.dispatch(disabled["id"], _second, inputs), 409, "policy_disabled")

            call_command("grant", "lab/relay", "alex", "reader")
            self.refused(self.dispatch(newer["id"], _second, inputs), 403, "forbidden")
        self.assertFalse(ActionRun.objects.filter(repo=self.repo_row).exists())

    def normalized(self, data, policy, commit):
        """The live receipt with database IDs, times, commit and policy replaced by the example's."""
        example = EXAMPLES["dispatched"]
        self.assertEqual(data["source_commit"], commit)
        self.assertEqual(data["latest_attempt"]["policy_id"], policy["id"])
        latest = example["latest_attempt"]
        attempt = dict(
            data["latest_attempt"],
            **{key: latest[key] for key in ("id", "admission_id", "policy_id", "created_at")},
        )
        jobs = data["latest_attempt"]["jobs"]
        attempt["jobs"] = [
            dict(row, **{k: example_row[k] for k in ("id", "created_at", "job_digest")})
            for row, example_row in zip(jobs, latest["jobs"], strict=True)
        ]
        summary = dict(
            data["attempts"][0],
            **{key: example["attempts"][0][key] for key in ("id", "admission_id", "created_at")},
        )
        return dict(
            data,
            **{key: example[key] for key in ("id", "number", "created_at", "source_commit")},
            latest_attempt=attempt,
            attempts=[summary],
        )
