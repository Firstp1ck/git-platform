"""`gp actions run logs` against real Actions log reads.

A dispatched run sends setup, main and post log text through the supervisor protocol, including
ANSI escapes, CRLF, a tab, a bidirectional override and a final line without LF. The failed job
publishes no output, a partial rerun reuses the build job, and the rerun's job overflows a small
log byte limit. The CLI's own validator has to accept every read and refuse altered copies, the
shared examples have to match once IDs and times are replaced, and reads must change nothing.
"""

import copy
import itertools
import json
from argparse import Namespace
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.utils import timezone

from hosting.models import ActionAttempt, ActionJob, ActionLogChunk, ActionRun, ActionStep

from . import test_actions_m5 as m5
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_landing import LandingCase
from .test_reviews import key

PATH = ".github/workflows/logs.yml"
WORKFLOW = """name: Logs
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo one
      - run: echo two
  test:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo test
"""
TIME = "2026-12-17T11:00:00.125Z"
EVIL = "\x1b[31mred\x1b[0m\ttab ‮ end\r\n"
# (phase, ordinal, log text) per step of the build job, in the order the supervisor sends them.
BUILD = (
    ("setup", 1, "Preparing workspace\n"),
    ("main", 1, "one\nneedle [a].*\n" + EVIL),
    ("main", 2, "two without newline"),
    ("post", 1, "cleanup needle done\n"),
)
LONG_LIMIT = 2048


class RunLogCliTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()
        self.scopes = (f"sc-{n}" for n in itertools.count())
        self.cli = cli_validator()

    def logs(self, run_id, job=None, client=None):
        query = f"?job={job}" if job is not None else ""
        return (client or self.member).get(f"{self.actions_url}/runs/{run_id}/logs{query}")

    def read(self, run_id, job=None):
        response = self.logs(run_id, job)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def namespace(self, run, job=None, find=None, context=2):
        return Namespace(
            action="actions_run_logs",
            id=self.repo_row.pk,
            run=run,
            job=job,
            find=find,
            context=context,
            account=None,
            anonymous=False,
        )

    def accepted(self, data, run, job=None, find=None, context=2):
        args = self.namespace(run, job, find, context)
        self.assertTrue(self.cli.validate(args, data), json.dumps(data, indent=1)[:4000])
        output = self.cli.human(args, data)
        self.assertTrue(all(line.isprintable() for line in output.split("\n")), output)
        return output

    def refused(self, data, run, job=None):
        self.assertFalse(self.cli.validate(self.namespace(run, job), data))

    def history(self):
        return (
            list(ActionRun.objects.order_by("pk").values()),
            list(ActionAttempt.objects.order_by("pk").values()),
            list(ActionJob.objects.order_by("pk").values()),
            list(ActionStep.objects.order_by("pk").values()),
            list(ActionLogChunk.objects.order_by("pk").values()),
        )

    def drain(self, test_log=None, fail=()):
        ran = []
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            while (claimed := self.poll(self.token, scope := next(self.scopes))) is not None:
                job_id = ActionJob.objects.get(pk=claimed["job_pk"]).job_id
                ran.append(job_id)
                observations = []
                if job_id == "build":
                    steps = BUILD
                else:
                    steps = (("main", 1, test_log),)
                for phase, ordinal, text in steps:
                    observations.append(("step_start", {"ordinal": ordinal, "phase": phase}))
                    end = {
                        "ordinal": ordinal,
                        "phase": phase,
                        "exit_code": 1 if job_id in fail else 0,
                    }
                    if text is not None:
                        end["log"] = text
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

    def test_logs_of_a_reused_job_an_empty_job_and_a_truncated_rerun(self):
        commit = self.commit_files({PATH: WORKFLOW}, "add logs")
        policy = self.approve(PATH, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            response = self.dispatch(policy["id"], ref=commit)
        self.assertEqual(response.status_code, 200, response.content)
        run_id = response.json()["id"]

        # Nothing is published while the build job waits for a worker.
        waiting = self.logs(run_id)
        self.assertEqual(waiting.status_code, 409, waiting.content)
        self.assertEqual(waiting.json(), EXAMPLES["logs_unavailable"])

        self.assertEqual(self.drain(fail={"test"}), ["build", "test"])
        first = ActionAttempt.objects.get(run_id=run_id, attempt_number=1)
        build, test = (ActionJob.objects.get(attempt=first, job_id=n) for n in ("build", "test"))
        original = self.read(run_id, build.pk)
        self.accepted(original, run_id, build.pk)
        self.assertEqual(original["attempt_number"], 1)
        # The failed job published, but recorded no output.
        empty = self.read(run_id, test.pk)
        self.assertEqual((empty["job_id"], empty["chunks"]), (test.pk, []))
        output = self.accepted(empty, run_id, test.pk)
        self.assertIn("No log output was recorded for this job.", output)

        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            rerun = self.owner.post(
                f"{self.actions_url}/runs/{run_id}/rerun",
                json.dumps({"request_id": key(), "failed": True}),
                content_type="application/json",
            )
        self.assertEqual(rerun.status_code, 200, rerun.content)
        second = ActionAttempt.objects.get(run_id=run_id, attempt_number=2)
        copy_row = ActionJob.objects.get(attempt=second, job_id="build")
        retry = ActionJob.objects.get(attempt=second, job_id="test")
        self.assertEqual(copy_row.reused_from_id, build.pk)

        # The rerun's new job is unpublished: 409 and no log bytes. A row from the earlier
        # attempt is not a job of the latest attempt, and the server never substitutes one.
        before = self.logs(run_id, retry.pk)
        self.assertEqual((before.status_code, before.json()), (409, EXAMPLES["logs_unavailable"]))
        self.assertNotIn(b"chunks", before.content)
        stale = self.logs(run_id, build.pk)
        self.assertEqual((stale.status_code, stale.json()), (404, EXAMPLES["not_found"]))

        # Without a selector the first job of the latest attempt is the reused build copy, which
        # reads the chunks of the row that ran under its own ID.
        reused = self.read(run_id)
        self.assertEqual(self.read(run_id, copy_row.pk), reused)
        self.assertEqual((reused["attempt_number"], reused["job_id"]), (2, copy_row.pk))
        self.assertEqual(reused["chunks"], original["chunks"])
        self.assertEqual(
            [
                (c["phase"], c["step_ordinal"], c["line_start"], c["line_count"])
                for c in reused["chunks"]
            ],
            [("setup", 1, 1, 1), ("main", 1, 2, 3), ("main", 2, 5, 1), ("post", 1, 6, 1)],
        )
        # The server strips ANSI escapes and turns CRLF into LF but keeps the tab and U+202E.
        self.assertEqual(reused["chunks"][1]["content"], "one\nneedle [a].*\nred\ttab ‮ end\n")
        rendered = self.accepted(reused, run_id)
        self.assertIn("Job %d is the first job of the latest attempt" % copy_row.pk, rendered)
        self.assertIn("L4  main 1  red\\ttab \\u202e end", rendered)
        self.assertIn("L5  main 2  two without newline", rendered)
        self.assertIn("L6  post 1  cleanup needle done", rendered)
        self.assertNotIn("‮", rendered)
        found = self.accepted(reused, run_id, copy_row.pk, find="needle [a].*", context=1)
        self.assertIn("  L2  main 1  one\n> L3  main 1  needle [a].*\n  L4  main 1  red", found)
        self.assertNotIn("L1 ", found)
        self.assertNotIn("L5 ", found)
        none = self.accepted(reused, run_id, copy_row.pk, find="NEEDLE")
        self.assertIn("No matches: none of the 6 lines contains the literal text.", none)

        # The rerun's job overflows a small log byte limit; the server stores a truncation notice.
        self.pool.log_bytes_max = LONG_LIMIT
        self.pool.save(update_fields=["log_bytes_max"])
        long_log = "".join(f"line {n} {'x' * 40}\n" for n in range(200))
        self.assertEqual(self.drain(test_log=long_log), ["test"])
        truncated = self.read(run_id, retry.pk)
        self.assertTrue(truncated["truncated"])
        (only,) = truncated["chunks"]
        self.assertTrue(only["truncated"])
        self.assertTrue(only["content"].endswith("[log truncated: exceeded job log byte limit]\n"))
        output = self.accepted(truncated, run_id, retry.pk)
        self.assertIn("Server truncation:", output)
        self.assertNotIn("Display limit", output)

        history = self.history()
        reads = [self.read(run_id), self.read(run_id, retry.pk)]
        self.assertEqual(self.history(), history)

        # Altered copies fail before anything is shown.
        self.refused(reused, run_id + 1)
        self.refused(reused, run_id, copy_row.pk + 1)
        for name, change in (
            ("sequence gap", lambda d: d["chunks"][1].update(seq=3)),
            ("line gap", lambda d: d["chunks"][2].update(line_start=6)),
            ("line count", lambda d: d["chunks"][1].update(line_count=4)),
            ("phase", lambda d: d["chunks"][3].update(phase="later")),
            ("summary flag", lambda d: d.update(truncated=True)),
            ("chunk flag", lambda d: d["chunks"][3].update(truncated=1)),
            ("unpublished", lambda d: d.update(published_at=None)),
            ("extra field", lambda d: d["chunks"][0].update(text="x")),
        ):
            with self.subTest(name=name):
                broken = copy.deepcopy(reused)
                change(broken)
                self.refused(broken, run_id)

        self.assertEqual(self.normalized(reads[0], run_id, copy_row.pk, 103), EXAMPLES["logs"])
        self.assertEqual(self.normalized(empty, run_id, test.pk, 107), EXAMPLES["logs_empty"])

        # Expired logs answer 410 for the job, even though its chunks are still stored. Reused
        # rows are immutable, so the rerun's own job expires.
        ActionJob.objects.filter(pk=retry.pk).update(
            log_expires_at=timezone.now() - timedelta(seconds=1)
        )
        expired = self.logs(run_id, retry.pk)
        self.assertEqual((expired.status_code, expired.json()), (410, EXAMPLES["logs_expired"]))

    def test_access_and_missing_runs(self):
        commit = self.commit_files({PATH: WORKFLOW}, "add logs")
        policy = self.approve(PATH, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            run_id = self.dispatch(policy["id"], ref=commit).json()["id"]
        self.assertEqual(self.logs(run_id + 1000).status_code, 404)
        self.assertEqual(self.logs(run_id, client=self.client).status_code, 401)
        outsider = get_user_model().objects.create_user("outsider", password="test-only")
        client = Client()
        client.force_login(outsider)
        response = self.logs(run_id, client=client)
        self.assertEqual(
            (response.status_code, response.json()), (404, EXAMPLES["repository_not_found"])
        )
        for query in ("?job=0", "?job=01", "?job=x", "?fields=id"):
            with self.subTest(query=query):
                bad = self.member.get(f"{self.actions_url}/runs/{run_id}/logs{query}")
                self.assertEqual(bad.status_code, 400, bad.content)

    def normalized(self, data, run_id, job_id, example_job):
        self.assertEqual((data["run_id"], data["job_id"]), (run_id, job_id))
        result = dict(data, run_id=51, job_id=example_job, published_at=TIME)
        if data["expires_at"] is not None:
            result["expires_at"] = TIME
        return result
