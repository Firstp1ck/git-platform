"""Check the shared gp example against a member's listing after a partial rerun."""

import hashlib
import json
from argparse import Namespace

from django.test import override_settings

from hosting import artifact_store

from . import test_actions_m5 as m5
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_actions_m6_access import PRODUCER
from .test_actions_m6_artifact_rpc import Running
from .test_landing import LandingCase
from .test_reviews import key


class ArtifactCliTests(m5.M5Helpers, LandingCase):
    def store(self, running, name, body):
        upload = artifact_store.reserve(
            running.job, name, len(body), content_type="application/octet-stream"
        )
        artifact_store.append(upload, 0, body)
        return artifact_store.finalize(
            upload, size=len(body), sha256=hashlib.sha256(body).hexdigest(), archive=False
        ).pk

    @override_settings(ACTIONS_ENABLED=True)
    def test_reused_build_and_two_probe_attempts(self):
        with self.captureOnCommitCallbacks(execute=True):
            attempt, self.token = self.start(PRODUCER)
        path = f"{self.actions_url}/runs/{attempt.run_id}"
        jobs = {job.job.job_id: job for job in (Running(self, "build-a"), Running(self, "probe-a"))}
        dist = self.store(jobs["build"], "dist", b"build")
        linux = self.store(jobs["build"], "dist+linux", b"abc")
        failed = self.store(jobs["probe"], "log", b"failed")
        jobs["build"].finish()
        jobs["probe"].finish(exit_code=1)
        rerun = self.owner.post(
            path + "/rerun",
            json.dumps({"request_id": key(), "failed": True}),
            content_type="application/json",
        )
        self.assertEqual(rerun.status_code, 200, rerun.content)
        probe = Running(self, "probe-b")
        passed = self.store(probe, "log", b"passed")
        probe.finish()
        self.assertTrue(
            attempt.run.attempts.get(attempt_number=2)
            .jobs.filter(reused_from=jobs["build"].job)
            .exists()
        )

        response = self.member.get(path + "/artifacts")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        cli = cli_validator()
        for action in ("actions_artifact_list", "actions_artifact_download"):
            self.assertTrue(cli.validate(Namespace(action=action), data), data)
        self.assertEqual([row["id"] for row in data["items"]], [passed, failed, linux, dist])
        for row, example in zip(data["items"], EXAMPLES["artifacts"]["items"], strict=True):
            row.update(id=example["id"], expires_at=example["expires_at"])
        self.assertEqual(data, EXAMPLES["artifacts"])
