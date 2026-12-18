"""`gp actions run list|show|jobs` against real Actions run reads.

A dispatched run is driven through the supervisor protocol, including a skipped step, matrix
cells and a job the graph skips, then rerun in part so the latest attempt reuses finished rows.
An automatic repository_dispatch run and a rejected admission share the page. The CLI's own
validator has to accept every read, the shared examples have to match once database IDs, times,
commits and digests are replaced, and the reads must leave the run history unchanged.
"""

import copy
import itertools
import json
from argparse import Namespace

from django.contrib.auth import get_user_model
from django.test import Client, override_settings

from hosting.actions import events as actions_events
from hosting.models import ActionAttempt, ActionJob, ActionRun, ActionStep

from . import test_actions_m5 as m5
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_landing import LandingCase
from .test_reviews import key

PATH = ".github/workflows/inspect.yml"
WORKFLOW = """name: Inspect
on:
  workflow_dispatch:
  repository_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - id: greet
        name: Greet
        run: echo greet
      - name: Never
        if: ${{ false }}
        run: echo never
  test:
    needs: build
    runs-on: ubuntu-latest
    strategy:
      matrix:
        os: [linux, bsd]
    steps:
      - run: echo test
  skipped:
    if: ${{ false }}
    runs-on: ubuntu-latest
    steps:
      - run: echo skipped
"""
# Step outputs the supervisor reports; terminal summaries must never show the value.
OUTPUT_VALUE = "step-output-value-3b9e"
SKIP = {"build": {2}}
TIME = "2026-12-17T11:00:00.125Z"
COMMITS = ("5" * 40, "6" * 40)
DIGEST = "d" * 64
# Example IDs per category, assigned in ascending order of the live values so that ordering
# relations (reused_from < id, newest first) survive normalization.
BASES = {"run": 51, "attempt": 61, "admission": 9, "job": 101, "policy": 20, "event": 31}


class RunReadCliTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()
        self.scopes = (f"sc-{n}" for n in itertools.count())
        self.cli = cli_validator()

    def read(self, path, client=None):
        response = (client or self.member).get(f"{self.actions_url}/{path}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def namespace(self, action, **fields):
        return Namespace(
            action=action, id=self.repo_row.pk, account=None, anonymous=False, **fields
        )

    def accepted(self, action, data, **fields):
        args = self.namespace(action, **fields)
        self.assertTrue(self.cli.validate(args, data), json.dumps(data, indent=1)[:4000])
        output = self.cli.human(args, data)
        self.assertTrue(output.isprintable() or "\n" in output)
        self.assertNotIn(OUTPUT_VALUE, output)
        return output

    def refused(self, action, data, **fields):
        self.assertFalse(self.cli.validate(self.namespace(action, **fields), data))

    def drain(self, fail=()):
        """Run every claimable job, skipping conditional steps and reporting one step output."""
        ran = []
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            while (claimed := self.poll(self.token, scope := next(self.scopes))) is not None:
                job_id = ActionJob.objects.get(pk=claimed["job_pk"]).job_id
                ran.append(job_id)
                observations = []
                for item in claimed["plan"]["steps"]:
                    ordinal = item["ordinal"]
                    if ordinal in SKIP.get(job_id, ()):
                        observations.append(("step_skip", {"ordinal": ordinal, "phase": "main"}))
                        continue
                    observations.append(("step_start", {"ordinal": ordinal, "phase": "main"}))
                    end = {
                        "ordinal": ordinal,
                        "phase": "main",
                        "exit_code": 1 if job_id in fail else 0,
                    }
                    if job_id == "build":
                        end["outputs"] = {"greeting": OUTPUT_VALUE}
                    observations.append(("step_end", end))
                observations += [
                    (
                        "cleanup_proof",
                        {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
                    ),
                    ("complete", {}),
                ]
                for response in self.observe(self.token, claimed, scope, observations):
                    self.assertEqual(response.status_code, 200, response.content)
        return ran

    def history(self):
        """Every stored row a read could change, to prove reads are side-effect free."""
        return (
            list(ActionRun.objects.order_by("pk").values()),
            list(ActionAttempt.objects.order_by("pk").values()),
            list(ActionJob.objects.order_by("pk").values()),
            list(ActionStep.objects.order_by("pk").values()),
        )

    def started(self, workflow=WORKFLOW):
        commit = self.commit_files({PATH: workflow}, "add inspect")
        policy = self.approve(PATH, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            response = self.dispatch(policy["id"], ref=commit)
        self.assertEqual(response.status_code, 200, response.content)
        return commit, policy, response.json()

    def test_long_step_identity_survives_real_reads(self):
        step_id, name = "s" * 65, "N" * 201
        workflow = WORKFLOW.replace("id: greet", f"id: {step_id}").replace(
            "name: Greet", f"name: {name}"
        )
        _, _, receipt = self.started(workflow)
        self.drain()
        run_id = receipt["id"]
        detail = self.read(f"runs/{run_id}")
        build = next(j for j in detail["latest_attempt"]["jobs"] if j["job_id"] == "build")
        step = build["steps"][0]
        self.assertEqual((step["step_id"], step["name"]), (step_id, name))
        self.accepted("actions_run_list", self.read("runs"), before=None)
        self.accepted("actions_run_show", detail, run=run_id)
        rendered = self.accepted("actions_run_jobs", detail, run=run_id)
        self.assertIn(name[:80] + "…", rendered)
        self.assertNotIn(name, rendered)

    def repository_dispatch(self):
        response = self.member.post(
            self.actions_url + "/dispatches",
            json.dumps(
                {"request_id": key(), "event_type": "ping", "client_payload": {"env": "qa"}}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            actions_events.process_events(repo=self.repo_row)

    def test_reads_cover_reruns_automatic_and_rejected_runs_and_match_examples(self):
        commit, policy, receipt = self.started()
        run_id = receipt["id"]
        first = self.read(f"runs/{run_id}")
        self.accepted("actions_run_show", first, run=run_id)
        jobs = {row["job_id"]: row for row in first["latest_attempt"]["jobs"]}
        # The graph skips the conditional job at once; build waits for a worker.
        self.assertEqual(jobs["skipped"]["status"], "skipped")
        self.assertEqual(jobs["build"]["status"], "waiting")
        self.assertEqual(jobs["build"]["steps"], [])

        # The first matrix cell fails and fail-fast cancels the other before it is claimed.
        self.assertEqual(self.drain(fail={"test"}), ["build", "test"])
        failed = self.read(f"runs/{run_id}")
        self.assertEqual(failed["status"], "failed")
        cells = sorted(
            r["status"] for r in failed["latest_attempt"]["jobs"] if r["job_id"] == "test"
        )
        self.assertEqual(cells, ["cancelled", "failed"])
        build = next(r for r in failed["latest_attempt"]["jobs"] if r["job_id"] == "build")
        self.assertEqual([s["status"] for s in build["steps"]], ["completed", "skipped"])
        self.assertEqual(build["steps"][0]["outputs"], {"greeting": OUTPUT_VALUE})
        self.accepted("actions_run_jobs", failed, run=run_id)

        # The owner reruns the failed cells; build and the skipped job are reused.
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            rerun = self.owner.post(
                f"{self.actions_url}/runs/{run_id}/rerun",
                json.dumps({"request_id": key(), "failed": True}),
                content_type="application/json",
            )
        self.assertEqual(rerun.status_code, 200, rerun.content)

        # A later default-branch change no longer matches the approval, so the next automatic
        # run is rejected at admission; the first repository_dispatch is admitted.
        self.repository_dispatch()
        self.commit_files({PATH: WORKFLOW.replace("echo test", "echo changed")}, "change inspect")
        self.repository_dispatch()

        before = self.history()
        page = self.read("runs")
        self.assertEqual(page["next"], None)
        self.accepted("actions_run_list", page, before=None)
        rejected, automatic, detail = page["items"]
        self.assertEqual(detail["id"], run_id)

        self.assertEqual(
            (rejected["status"], rejected["latest_attempt"]["policy_id"]), ("rejected", None)
        )
        self.assertEqual(rejected["latest_attempt"]["jobs"], [])
        self.assertEqual(rejected["latest_attempt"]["reason"], "approval_fingerprint_mismatch")
        show = self.accepted("actions_run_show", rejected, run=rejected["id"])
        self.assertIn("Jobs none: admission was rejected (approval_fingerprint_mismatch)", show)
        self.assertIn("No approved policy", show)

        latest = automatic["latest_attempt"]
        self.assertEqual(
            (automatic["event_name"], latest["trigger_kind"]), ("repository_dispatch", "automatic")
        )
        self.assertEqual(sorted(latest["inputs"]), ["action", "event_id", "ref"])
        show = self.accepted("actions_run_show", automatic, run=automatic["id"])
        self.assertIn("Inputs 3: action, event_id, ref", show)

        self.assertEqual(self.read(f"runs/{run_id}"), detail)
        latest = detail["latest_attempt"]
        self.assertEqual((detail["attempt_count"], latest["attempt_number"]), (2, 2))
        self.assertEqual((latest["actor"], latest["triggering_actor"]), ("alex", "lab"))
        state = {
            (r["job_id"], r["matrix_key"]): (r["status"], r["reused_from"] is not None)
            for r in latest["jobs"]
        }
        self.assertEqual(
            sorted(state.items()),
            [
                (("build", ""), ("succeeded", True)),
                (("skipped", ""), ("skipped", True)),
                (("test", '000:{"os":"linux"}'), ("waiting", False)),
                (("test", '001:{"os":"bsd"}'), ("waiting", False)),
            ],
            state,
        )
        show = self.accepted("actions_run_show", detail, run=run_id)
        self.assertIn("Started by alex; this attempt was requested by lab", show)
        self.assertIn("Jobs 4: 2 waiting, 1 succeeded, 1 skipped, 2 reused", show)
        self.assertIn("Attempt history (newest first):", show)
        output = self.accepted("actions_run_jobs", detail, run=run_id)
        reused = next(r for r in latest["jobs"] if r["job_id"] == "build")
        self.assertIn(f"reused from job {reused['reused_from']}", output)
        self.assertIn("main 2  Never  skipped", output)
        self.assertIn("outputs 1", output)
        # The reused row reads the steps and logs of the row that ran.
        self.assertEqual(reused["steps"], build["steps"])

        # The cursor continues below the given run ID and an exhausted cursor is an empty page.
        older = self.read(f"runs?before={automatic['id']}")
        self.accepted("actions_run_list", older, before=automatic["id"])
        self.assertEqual([row["id"] for row in older["items"]], [run_id])
        empty = self.read(f"runs?before={run_id}")
        self.assertEqual(empty, EXAMPLES["runs_empty"])
        self.accepted("actions_run_list", empty, before=run_id)

        # A reader can inspect runs; reads leave every stored row unchanged.
        self.assertEqual(self.history(), before)

        # The validator refuses a mismatched run ID or cursor and an inconsistent latest attempt.
        self.refused("actions_run_show", detail, run=run_id + 1)
        self.refused("actions_run_list", page, before=rejected["id"])
        broken = copy.deepcopy(detail)
        broken["attempts"][0]["status"] = "succeeded"
        self.refused("actions_run_show", broken, run=run_id)
        broken = copy.deepcopy(page)
        # A malformed step deep inside the last run on the page fails the whole page.
        last = broken["items"][-1]["latest_attempt"]["jobs"]
        next(row for row in last if row["steps"])["steps"][0]["phase"] = "later"
        self.refused("actions_run_list", broken, before=None)

        self.assertEqual(
            self.normalized([page, detail], commit, policy),
            [EXAMPLES["runs"], EXAMPLES["run"]],
        )

    def test_access_and_missing_runs(self):
        _commit, _policy, receipt = self.started()
        path = f"{self.actions_url}/runs/{receipt['id']}"
        missing = self.member.get(f"{self.actions_url}/runs/{receipt['id'] + 1000}")
        self.assertEqual((missing.status_code, missing.json()), (404, EXAMPLES["not_found"]))
        self.assertEqual(self.client.get(path).status_code, 401)
        outsider = get_user_model().objects.create_user("outsider", password="test-only")
        client = Client()
        client.force_login(outsider)
        for route in (path, f"{self.actions_url}/runs"):
            with self.subTest(route=route):
                response = client.get(route)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.json(), EXAMPLES["repository_not_found"])
        bad = self.member.get(f"{self.actions_url}/runs?before=0")
        self.assertEqual(bad.status_code, 400)
        extra = self.member.get(f"{path}?fields=id")
        self.assertEqual(extra.status_code, 400)

    def normalized(self, documents, commit, policy):
        """The live documents with database IDs, times, commits and digests replaced."""
        found = {name: set() for name in BASES}

        def collect(value, context):
            if isinstance(value, dict):
                for name, item in value.items():
                    category = category_of(context, name)
                    if category and item is not None:
                        found[category].add(item)
                    collect(item, (*context, name))
            elif isinstance(value, list):
                for item in value:
                    collect(item, context)

        collect(documents, ())
        maps = {
            name: {live: BASES[name] + index for index, live in enumerate(sorted(values))}
            for name, values in found.items()
        }
        self.assertEqual(maps["policy"], {policy["id"]: BASES["policy"]})
        commits = {commit: COMMITS[0]}

        def replace(value, context):
            if isinstance(value, dict):
                result = {}
                for name, item in value.items():
                    category = category_of(context, name)
                    if category and item is not None:
                        result[name] = maps[category][item]
                    elif name.endswith("_at") and item is not None:
                        result[name] = TIME
                    elif name == "source_commit":
                        if item not in commits:
                            commits[item] = COMMITS[len(commits)]
                        result[name] = commits[item]
                    elif name == "job_digest":
                        result[name] = DIGEST
                    else:
                        result[name] = replace(item, (*context, name))
                return result
            if isinstance(value, list):
                return [replace(item, context) for item in value]
            return value

        return replace(documents, ())


def category_of(context, name):
    """Which ID space a field belongs to, from its name and where it sits in the document."""
    parent = context[-1] if context else None
    if name == "admission_id":
        return "admission"
    if name == "policy_id" and parent == "latest_attempt":
        return "policy"
    if name == "event_id" and parent == "inputs":
        return "event"
    if name in ("id", "reused_from") and parent == "jobs":
        return "job"
    if name == "id" and parent in ("latest_attempt", "attempts"):
        return "attempt"
    if name == "id" and parent in ("items", None):
        return "run"
    if name == "next" and parent is None:
        return "run"
    return None
