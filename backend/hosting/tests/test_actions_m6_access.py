"""M6 item 34: artifact access across runs, and the rechecks every transfer repeats."""

import hashlib
import itertools
import json
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.db import IntegrityError, transaction
from django.test import override_settings

from hosting import artifact_store, artifacts
from hosting.actions import grants
from hosting.models import ActionCompatFailure, ActionJob, ActionRun, RunArtifact

from . import test_actions_m5 as m5
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers, Running
from .test_actions_m6_artifacts import archive
from .test_landing import LandingCase
from .test_reviews import key

PRODUCER_PATH = ".github/workflows/producer.yml"
PRODUCER = """name: Producer
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  probe:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - run: echo probe
"""

READER_PATH = ".github/workflows/reader.yml"
READER = """name: Reader
on:
  workflow_dispatch:
permissions:
  actions: read
  contents: read
jobs:
  fetch:
    runs-on: ubuntu-latest
    steps:
      - run: echo fetch
  blind:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - run: echo blind
"""

LOG = archive(("log.txt", b"probe failed\n"))


def make_public(case):
    resp = case.owner.post(
        f"/api/v1/repos/{case.repo_row.pk}/visibility",
        json.dumps(
            {
                "visibility": "public",
                "confirm": f"{case.repo_row.owner.username}/{case.repo_row.name}",
                "request_id": key(),
            }
        ),
        content_type="application/json",
    )
    case.assertEqual(resp.status_code, 200, resp.content)


class ArtifactAccessTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({PRODUCER_PATH: PRODUCER, READER_PATH: READER}, "add workflows")
        self.producer_policy = self.approve(PRODUCER_PATH, self.commit)
        self.reader_policy = self.approve(READER_PATH, self.commit)
        _pool, self.token = self.enroll()
        self.scopes = (f"m6-access-{n}" for n in itertools.count())
        self.api = f"/_actions/api/v3/repos/{self.repo_row.owner.username}/{self.repo_row.name}"

    def dispatch_run(self, policy):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionRun.objects.get(pk=resp.json()["id"])

    def claim_all(self, count):
        claimed = [Running(self, next(self.scopes)) for _ in range(count)]
        return {running.job.job_id: running for running in claimed}

    def produce(self, *, finish=True):
        """A producer run: `build` uploads `dist`; `probe` uploads `log` and then fails, which
        `continue-on-error` lets the run survive. Returns the run, its jobs and the artifact IDs."""
        run = self.dispatch_run(self.producer_policy)
        jobs = self.claim_all(2)
        _, built = self.upload(jobs["build"], "dist")
        _, probed = self.upload(jobs["probe"], "log", LOG)
        if finish:
            jobs["build"].finish()
            jobs["probe"].finish(exit_code=1)
            self.assertEqual(run.attempts.get().status, "succeeded")
            self.assertEqual(ActionJob.objects.get(pk=jobs["probe"].job.pk).status, "failed")
        return run, jobs, int(built["artifact_id"]), int(probed["artifact_id"])

    def read(self):
        self.dispatch_run(self.reader_policy)
        return self.claim_all(2)

    def rest(self, running, path, **params):
        return self.client.get(self.api + path, params, HTTP_AUTHORIZATION=f"Bearer {running.github_token}")

    def zip_url(self, running, artifact_id):
        resp = self.rest(running, f"/actions/artifacts/{artifact_id}/zip")
        self.assertEqual(resp.status_code, 302, resp.content)
        return resp["Location"]

    def cancel(self, running):
        resp = self.owner.post(
            f"{self.actions_url}/runs/{running.job.attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_another_runs_artifacts_are_listed_and_downloaded_through_the_rest_api(self):
        run, _jobs, dist_id, log_id = self.produce()
        readers = self.read()
        fetch = readers["fetch"]

        listed = self.rest(fetch, f"/actions/runs/{run.pk}/artifacts")
        self.assertEqual(listed.status_code, 200, listed.content)
        body = listed.json()
        # The failed job's `log` is a diagnostic of its own run and is not listed.
        self.assertEqual((body["total_count"], [a["name"] for a in body["artifacts"]]), (1, ["dist"]))
        entry = body["artifacts"][0]
        self.assertEqual(
            {k: entry[k] for k in ("id", "size_in_bytes", "expired", "digest")},
            {"id": dist_id, "size_in_bytes": len(ZIP), "expired": False, "digest": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"},
        )
        self.assertEqual(entry["workflow_run"]["id"], run.pk)
        self.assertTrue(entry["archive_download_url"].endswith(f"/actions/artifacts/{dist_id}/zip"))
        named = self.rest(fetch, f"/actions/runs/{run.pk}/artifacts", name="dist").json()
        self.assertEqual([a["id"] for a in named["artifacts"]], [dist_id])
        self.assertEqual(self.rest(fetch, f"/actions/runs/{run.pk}/artifacts", name="log").json()["total_count"], 0)

        location = self.zip_url(fetch, dist_id)
        self.assertIn("/_actions/runtime/blob/", location)
        download = self.blob("get", location)
        self.assertEqual((download.status_code, download.content), (200, ZIP))
        self.assertEqual(self.rest(fetch, f"/actions/artifacts/{log_id}/zip").status_code, 404)
        self.assertEqual(self.rest(fetch, f"/actions/artifacts/{dist_id + log_id}/zip").status_code, 404)

        # Without `actions: read` neither route answers.
        blind = readers["blind"]
        for path in (f"/actions/runs/{run.pk}/artifacts", f"/actions/artifacts/{dist_id}/zip"):
            refused = self.rest(blind, path)
            self.assertEqual((refused.status_code, refused.json()["code"]), (403, "actions_insufficient_scope"))
        # Formats other than zip are unsupported calls, which fail the job.
        tar = self.rest(fetch, f"/actions/artifacts/{dist_id}/tar")
        self.assertEqual((tar.status_code, tar.json()["code"]), (501, "actions_compat_unsupported"))

    def test_a_run_that_has_not_passed_refuses_and_fails_the_reading_job(self):
        run, jobs, dist_id, _log_id = self.produce(finish=False)
        readers = self.read()
        fetch = readers["fetch"]
        for path in (f"/actions/runs/{run.pk}/artifacts", f"/actions/artifacts/{dist_id}/zip"):
            refused = self.rest(fetch, path)
            self.assertEqual((refused.status_code, refused.json()["code"]), (403, "artifact_run_not_passed"))
        # A job reads its own run through the runtime service, not the REST API.
        own = self.rest(fetch, f"/actions/runs/{fetch.job.attempt.run_id}/artifacts")
        self.assertEqual((own.status_code, own.json()["code"]), (403, "artifact_run_not_passed"))
        self.assertEqual(
            ActionCompatFailure.objects.filter(job=fetch.job, code="artifact_run_not_passed").count(), 3
        )
        # A producer run that failed outright never becomes readable.
        jobs["build"].finish(exit_code=1)
        jobs["probe"].finish()
        self.assertEqual(run.attempts.get().status, "failed")
        refused = self.rest(fetch, f"/actions/runs/{run.pk}/artifacts")
        self.assertEqual(refused.json()["code"], "artifact_run_not_passed")

    def test_artifacts_made_before_a_visibility_change_are_not_readable(self):
        run, _jobs, dist_id, _log_id = self.produce()
        make_public(self)
        fetch = self.read()["fetch"]
        for path in (f"/actions/runs/{run.pk}/artifacts", f"/actions/artifacts/{dist_id}/zip"):
            refused = self.rest(fetch, path)
            self.assertEqual((refused.status_code, refused.json()["code"]), (403, "artifact_audience_changed"))

    def test_a_rerun_after_a_visibility_change_does_not_carry_older_artifacts(self):
        run, jobs, dist_id, _log_id = self.produce()
        make_public(self)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.owner.post(
                f"{self.actions_url}/runs/{run.pk}/rerun",
                json.dumps({"request_id": key(), "jobs": ["probe"]}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        second = run.attempts.order_by("-attempt_number").first()
        self.assertEqual(second.jobs.get(job_id="build").reused_from_id, jobs["build"].job.pk)
        probe = Running(self, next(self.scopes))
        self.assertEqual((probe.job.job_id, probe.job.attempt_id), ("probe", second.pk))
        _, fresh = self.upload(probe, "log", LOG)
        probe.finish()
        self.assertEqual(run.attempts.get(pk=second.pk).status, "succeeded")

        # The run passed under the reader's audience, but `dist` was made while the repository
        # was private: only the artifact made after the change is readable.
        fetch = self.read()["fetch"]
        listed = self.rest(fetch, f"/actions/runs/{run.pk}/artifacts").json()
        self.assertEqual([a["id"] for a in listed["artifacts"]], [int(fresh["artifact_id"])])
        self.assertEqual(self.rest(fetch, f"/actions/artifacts/{dist_id}/zip").status_code, 404)
        self.assertEqual(self.blob("get", self.zip_url(fetch, int(fresh["artifact_id"]))).content, LOG)

    def test_a_cross_run_transfer_rechecks_the_reading_job(self):
        _run, _jobs, dist_id, _log_id = self.produce()
        fetch = self.read()["fetch"]
        location = self.zip_url(fetch, dist_id)
        query = dict(parse_qsl(urlsplit(location).query))
        # The URL is bound to the grant that obtained it: another grant ID breaks the signature,
        # and dropping the binding is refused.
        for changed in ({**query, "rg": str(int(query["rg"]) + 1)}, {k: v for k, v in query.items() if k != "rg"}):
            moved = location.split("?")[0] + "?" + urlencode(changed)
            self.assertEqual(self.blob("get", moved)["x-ms-error-code"], "AuthenticationFailed")
        self.assertEqual(self.blob("get", location).status_code, 200)
        self.cancel(fetch)
        refused = self.blob("get", location)
        self.assertEqual((refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed"))

    def test_a_download_rechecks_after_reading_the_bytes(self):
        _run, _jobs, dist_id, _log_id = self.produce()
        fetch = self.read()["fetch"]
        location = self.zip_url(fetch, dist_id)
        real_content = artifact_store.content

        def revoked_while_reading(row):
            data = real_content(row)
            grants.revoke_job_grants(fetch.job, "test_revoked")
            return data

        with patch.object(artifact_store, "content", side_effect=revoked_while_reading):
            refused = self.blob("get", location)
        self.assertEqual((refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed"))

    def test_same_run_transfers_recheck_cancellation(self):
        run = self.dispatch_run(self.producer_policy)
        build = self.claim_all(2)["build"]
        created = self.ok(build.runtime_token, "CreateArtifact", {**build.ids, "name": "late", "version": 4})
        self.upload(build, "dist")
        signed = self.ok(build.runtime_token, "GetSignedArtifactURL", {**build.ids, "name": "dist"})["signed_url"]
        self.assertEqual(self.blob("get", signed).status_code, 200)
        self.cancel(build)
        self.assertEqual(run.attempts.get().jobs.get(pk=build.job.pk).cancel_requested, True)
        for method, url in (("get", signed), ("put", created["signed_upload_url"])):
            refused = self.blob(method, url, b"x") if method == "put" else self.blob(method, url)
            self.assertEqual((refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed"))

    def test_actions_artifacts_stay_out_of_native_listings_promotion_and_spaces(self):
        _run, _jobs, dist_id, _log_id = self.produce()
        # Native listings, reads and promotion select from `artifacts.rows`, which holds only
        # artifacts of native runs, so no Actions artifact can be promoted from there.
        self.assertFalse(artifacts.rows(self.repo_row).filter(pk=dist_id).exists())
        # An Actions artifact never gains a space audience.
        with self.assertRaises(IntegrityError), transaction.atomic():
            RunArtifact.objects.filter(pk=dist_id).update(space_id=1)
