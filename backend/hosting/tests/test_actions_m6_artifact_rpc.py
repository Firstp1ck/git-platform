"""M6 item 33: the artifact v4 Twirp service and signed blob transfers."""

import base64
import hashlib
import itertools
import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote, urlsplit

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store
from hosting.actions import artifact_rpc
from hosting.models import ActionAttempt, ActionJob, JobAttempt, RunArtifact

from . import test_actions_m5 as m5
from . import test_actions_m5_reruns as reruns
from .test_actions_m6_artifacts import archive
from .test_landing import LandingCase

WORKFLOW = """name: Artifacts
on:
  workflow_dispatch:
jobs:
  produce:
    runs-on: ubuntu-latest
    steps:
      - run: echo produce
  consume:
    needs: produce
    runs-on: ubuntu-latest
    steps:
      - run: echo consume
  later:
    needs: consume
    runs-on: ubuntu-latest
    steps:
      - run: echo later
  other:
    runs-on: ubuntu-latest
    steps:
      - run: echo other
"""

SERVICE = "/_actions/runtime/twirp/github.actions.results.api.v1.ArtifactService/"
ZIP = archive(("color.txt", b"green\n"), ("dist/app.js", b"x" * 300))


def block_id(n):
    return base64.b64encode(f"block-{n:04d}".encode()).decode()


def block_list(*ids):
    entries = "".join(f"<Latest>{i}</Latest>" for i in ids)
    return f'<?xml version="1.0" encoding="utf-8"?><BlockList>{entries}</BlockList>'.encode()


class Running:
    """One claimed job: its row, runtime token and supervisor observation sequence."""

    def __init__(self, case, scope):
        self.case, self.scope = case, scope
        self.claimed = case.poll(case.token, scope)
        case.assertIsNotNone(self.claimed)
        self.job = ActionJob.objects.get(pk=self.claimed["job_pk"])
        self.sequence = itertools.count(1)
        cid = self.claimed["claim_id"]
        permit = case.sup_post(case.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"})
        case.assertEqual(permit.status_code, 200, permit.content)
        self.runtime_token = permit.json()["grants"]["runtime_token"]
        self.transfer_token = permit.json()["grants"]["transfer_token"]
        self.observe("launch_ack", {"permit_id": permit.json()["permit_id"]})
        self.job.refresh_from_db()
        case.assertEqual(self.job.status, "running")

    @property
    def ids(self):
        return {"workflow_run_backend_id": str(self.job.attempt.run_id), "workflow_job_run_backend_id": str(self.job.pk)}

    def observe(self, kind, payload):
        cid = self.claimed["claim_id"]
        n = next(self.sequence)
        with self.case.captureOnCommitCallbacks(execute=True):
            resp = self.case.sup_post(
                self.case.token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": n,
                    "message_id": f"{cid}-{n}",
                    "kind": kind,
                    "job_digest": self.claimed["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": self.scope,
                    "payload": payload,
                },
            )
        self.case.assertEqual(resp.status_code, 200, resp.content)

    def finish(self):
        for step in self.claimed["plan"]["steps"]:
            self.observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            self.observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
        self.observe("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        self.observe("complete", {})


class ArtifactRpcHelpers:
    def rpc(self, token, method, body, *, content_type="application/json"):
        return self.client.post(
            SERVICE + method,
            data=json.dumps(body) if content_type == "application/json" else body,
            content_type=content_type,
            HTTP_AUTHORIZATION=f"Bearer {token}" if token else "",
        )

    def ok(self, token, method, body):
        resp = self.rpc(token, method, body)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def twirp_error(self, resp):
        return resp.status_code, resp.json()["code"]

    def blob(self, method, url, data=b"", **headers):
        parts = urlsplit(url)
        target = f"{parts.path}?{parts.query}"
        call = getattr(self.client, method)
        if method == "put":
            return call(target, data=data, content_type="application/octet-stream", **headers)
        return call(target, **headers)

    def upload(self, running, name="dist", body=ZIP, *, blocks=None):
        """CreateArtifact, the blob transfer upload-artifact makes, then FinalizeArtifact."""
        created = self.ok(running.runtime_token, "CreateArtifact", {**running.ids, "name": name, "version": 4})
        url = created["signed_upload_url"]
        if blocks is None:
            blocks = [body]
        ids = [block_id(n) for n in range(len(blocks))]
        for bid, chunk in zip(ids, blocks):
            self.assertEqual(self.blob("put", f"{url}&comp=block&blockid={quote(bid)}", chunk).status_code, 201)
        self.assertEqual(self.blob("put", f"{url}&comp=blocklist", block_list(*ids)).status_code, 201)
        finalized = self.ok(
            running.runtime_token,
            "FinalizeArtifact",
            {**running.ids, "name": name, "size": str(len(body)), "hash": f"sha256:{hashlib.sha256(body).hexdigest()}"},
        )
        return url, finalized


class ArtifactRpcTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.attempt, self.token = self.start(WORKFLOW)
        self.scopes = (f"m6-rpc-{n}" for n in itertools.count())
        first, second = Running(self, next(self.scopes)), Running(self, next(self.scopes))
        by_id = {r.job.job_id: r for r in (first, second)}
        self.producer, self.other = by_id["produce"], by_id["other"]

    def next_job(self, job_id):
        running = Running(self, next(self.scopes))
        self.assertEqual(running.job.job_id, job_id)
        return running

    def test_the_runtime_token_names_its_own_run_and_job(self):
        header, payload, secret = self.producer.runtime_token.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        run_id, job_id = self.producer.ids.values()
        self.assertEqual(claims["scp"], f"Actions.Results:{run_id}:{job_id}")
        self.assertGreater(len(secret), 40)
        # The payload is public: the same claims with another secret do not authenticate.
        forged = f"{header}.{payload}.{'A' * len(secret)}"
        self.assertEqual(self.twirp_error(self.rpc(forged, "ListArtifacts", self.producer.ids)), (401, "unauthenticated"))

    def test_an_artifact_travels_from_its_producer_to_a_job_that_needs_it(self):
        url, finalized = self.upload(self.producer)
        row = RunArtifact.objects.get(pk=int(finalized["artifact_id"]))
        self.assertEqual((row.filename, row.size, row.reservation.job_id), ("dist", len(ZIP), self.producer.job.pk))
        # The upload URL closes with the upload.
        self.assertEqual(self.blob("put", f"{url}&comp=block&blockid={quote(block_id(9))}", b"late").status_code, 409)
        self.producer.finish()
        consumer = self.next_job("consume")

        listed = self.ok(consumer.runtime_token, "ListArtifacts", {**consumer.ids, "name_filter": "dist"})["artifacts"]
        self.assertEqual(len(listed), 1)
        entry = listed[0]
        self.assertEqual(
            {k: entry[k] for k in ("workflow_run_backend_id", "workflow_job_run_backend_id", "database_id", "name", "size", "digest")},
            {
                **self.producer.ids,
                "database_id": finalized["artifact_id"],
                "name": "dist",
                "size": str(len(ZIP)),
                "digest": f"sha256:{hashlib.sha256(ZIP).hexdigest()}",
            },
        )
        by_id = self.ok(consumer.runtime_token, "ListArtifacts", {**consumer.ids, "id_filter": entry["database_id"]})
        self.assertEqual(by_id["artifacts"], listed)
        wrapped = self.ok(consumer.runtime_token, "ListArtifacts", {**consumer.ids, "name_filter": {"value": "nope"}})
        self.assertEqual(wrapped["artifacts"], [])

        signed = self.ok(
            consumer.runtime_token,
            "GetSignedArtifactURL",
            {
                "workflow_run_backend_id": entry["workflow_run_backend_id"],
                "workflow_job_run_backend_id": entry["workflow_job_run_backend_id"],
                "name": "dist",
            },
        )["signed_url"]
        download = self.blob("get", signed)
        self.assertEqual((download.status_code, download.content), (200, ZIP))
        self.assertEqual((download["Content-Type"], download["Accept-Ranges"]), ("application/zip", "bytes"))
        part = self.blob("get", signed, HTTP_RANGE="bytes=2-5")
        self.assertEqual((part.status_code, part.content, part["Content-Range"]), (206, ZIP[2:6], f"bytes 2-5/{len(ZIP)}"))
        tail = self.blob("get", signed, HTTP_RANGE=f"bytes={len(ZIP) - 3}-")
        self.assertEqual((tail.status_code, tail.content), (206, ZIP[-3:]))
        self.assertEqual(self.blob("get", signed, HTTP_RANGE=f"bytes={len(ZIP)}-").status_code, 416)
        head = self.blob("head", signed)
        self.assertEqual((head.status_code, head["Content-Length"]), (200, str(len(ZIP))))

        # A transitive dependent reads it too, after the producer's job and claim have ended.
        consumer.finish()
        later = self.next_job("later")
        listed_later = self.ok(later.runtime_token, "ListArtifacts", later.ids)["artifacts"]
        self.assertEqual([a["database_id"] for a in listed_later], [finalized["artifact_id"]])

    def test_reads_are_limited_to_the_job_and_the_jobs_it_needs(self):
        self.upload(self.producer)
        # `other` runs alongside but does not need the producer.
        self.assertEqual(self.ok(self.other.runtime_token, "ListArtifacts", self.other.ids)["artifacts"], [])
        refused = self.rpc(self.other.runtime_token, "GetSignedArtifactURL", {**self.producer.ids, "name": "dist"})
        self.assertEqual(self.twirp_error(refused), (404, "not_found"))
        # The producer reads its own finished artifact.
        own = self.ok(self.producer.runtime_token, "ListArtifacts", self.producer.ids)["artifacts"]
        self.assertEqual([a["name"] for a in own], ["dist"])
        # Writes and listings must use the caller's own IDs.
        for method, body in (
            ("ListArtifacts", self.producer.ids),
            ("CreateArtifact", {**self.producer.ids, "name": "as-producer", "version": 4}),
            ("FinalizeArtifact", {**self.producer.ids, "name": "dist", "size": "1", "hash": "sha256:" + "0" * 64}),
            ("DeleteArtifact", {**self.producer.ids, "name": "dist"}),
        ):
            with self.subTest(method=method):
                self.assertEqual(
                    self.twirp_error(self.rpc(self.other.runtime_token, method, body)), (403, "permission_denied")
                )
        self.assertFalse(RunArtifact.objects.filter(purged=True).exists())

    def test_an_upload_not_yet_finalized_is_not_listed(self):
        created = self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "dist", "version": 4})
        self.assertEqual(self.blob("put", created["signed_upload_url"], ZIP).status_code, 201)
        self.assertEqual(self.ok(self.producer.runtime_token, "ListArtifacts", self.producer.ids)["artifacts"], [])
        refused = self.rpc(self.producer.runtime_token, "GetSignedArtifactURL", {**self.producer.ids, "name": "dist"})
        self.assertEqual(self.twirp_error(refused), (404, "not_found"))
        # Put Blob uploads the whole body at once.
        self.ok(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {**self.producer.ids, "name": "dist", "size": len(ZIP), "hash": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"},
        )

    def test_signed_urls_bind_their_direction_token_and_expiry(self):
        url, _ = self.upload(self.producer)
        signed = self.ok(self.producer.runtime_token, "GetSignedArtifactURL", {**self.producer.ids, "name": "dist"})["signed_url"]
        self.assertEqual(self.blob("get", signed).status_code, 200)
        token = urlsplit(signed).path.rsplit("/", 1)[1]
        tampered = [
            signed.replace("sp=r", "sp=w"),
            signed.replace("&sig=", "&sig=0")[: len(signed)],
            signed.replace(token, "f" * 32),
            url.replace("sp=w", "sp=r"),
        ]
        for target in tampered:
            with self.subTest(target=target):
                response = self.blob("get", target)
                self.assertEqual((response.status_code, response["x-ms-error-code"]), (403, "AuthenticationFailed"))
        # A download URL cannot upload, and an upload URL cannot download.
        self.assertEqual(self.blob("put", signed, b"x").status_code, 405)
        self.assertEqual(self.blob("get", url).status_code, 405)
        later = timezone.now() + artifact_rpc.DOWNLOAD_TTL + timedelta(seconds=5)
        with patch.object(artifact_rpc.timezone, "now", return_value=later):
            expired = self.blob("get", signed)
        self.assertEqual((expired.status_code, expired["x-ms-error-code"]), (403, "AuthenticationFailed"))
        # A deleted artifact can no longer be downloaded.
        self.ok(self.producer.runtime_token, "DeleteArtifact", {**self.producer.ids, "name": "dist"})
        self.assertEqual(self.blob("get", signed).status_code, 404)

    def test_blocks_are_committed_in_the_order_they_were_sent(self):
        created = self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "dist", "version": 4})
        url = created["signed_upload_url"]
        first, second = ZIP[:100], ZIP[100:]

        def put_block(n, data):
            return self.blob("put", f"{url}&comp=block&blockid={quote(block_id(n))}", data).status_code

        self.assertEqual(put_block(0, first), 201)
        self.assertEqual(put_block(1, b"wrong"), 201)
        # Sending the last block again replaces it.
        self.assertEqual(put_block(1, second), 201)
        self.assertEqual(put_block(0, first), 409)
        self.assertEqual(self.blob("put", f"{url}&comp=block", b"x").status_code, 400)
        self.assertEqual(self.blob("put", f"{url}&comp=blocklist", block_list(block_id(1), block_id(0))).status_code, 400)
        self.assertEqual(self.blob("put", url, ZIP).status_code, 409)
        self.assertEqual(self.blob("put", f"{url}&comp=blocklist", block_list(block_id(0), block_id(1))).status_code, 201)
        self.ok(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {**self.producer.ids, "name": "dist", "size": str(len(ZIP)), "hash": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"},
        )
        self.assertEqual(artifact_store.content(RunArtifact.objects.get()), ZIP)

    def test_names_are_unique_per_attempt_until_deleted(self):
        self.upload(self.producer)
        taken = self.rpc(self.other.runtime_token, "CreateArtifact", {**self.other.ids, "name": "dist", "version": 4})
        self.assertEqual(self.twirp_error(taken), (409, "already_exists"))
        # Only the producer may delete it; overwrite deletes and uploads again.
        missing = self.rpc(self.other.runtime_token, "DeleteArtifact", {**self.other.ids, "name": "dist"})
        self.assertEqual(self.twirp_error(missing), (404, "not_found"))
        deleted = self.ok(self.producer.runtime_token, "DeleteArtifact", {**self.producer.ids, "name": "dist"})
        old = RunArtifact.objects.get(pk=int(deleted["artifact_id"]))
        self.assertTrue(old.purged)
        self.assertFalse(artifact_store.installed_path(old.reservation).exists())
        new_body = archive(("color.txt", b"blue\n"))
        _url, finalized = self.upload(self.producer, body=new_body)
        self.assertNotEqual(finalized["artifact_id"], deleted["artifact_id"])
        listed = self.ok(self.producer.runtime_token, "ListArtifacts", self.producer.ids)["artifacts"]
        self.assertEqual([(a["database_id"], a["size"]) for a in listed], [(finalized["artifact_id"], str(len(new_body)))])

    def test_uploads_are_verified_and_bounded(self):
        created = self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "dist", "version": 4})
        url = created["signed_upload_url"]
        self.assertEqual(self.blob("put", url, ZIP).status_code, 201)
        for body, expected in (
            ({"size": str(len(ZIP)), "hash": "sha256:" + "0" * 64}, (400, "invalid_argument")),
            ({"size": str(len(ZIP) + 1), "hash": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"}, (400, "invalid_argument")),
            ({"size": "-1", "hash": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"}, (400, "invalid_argument")),
            ({"size": str(len(ZIP)), "hash": hashlib.sha256(ZIP).hexdigest()}, (400, "invalid_argument")),
        ):
            with self.subTest(body=body):
                resp = self.rpc(self.producer.runtime_token, "FinalizeArtifact", {**self.producer.ids, "name": "dist", **body})
                self.assertEqual(self.twirp_error(resp), expected)
        # A body that is not a zip is refused at finalize.
        created = self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "plain", "version": 4})
        self.assertEqual(self.blob("put", created["signed_upload_url"], b"not a zip").status_code, 201)
        resp = self.rpc(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {**self.producer.ids, "name": "plain", "size": "9", "hash": f"sha256:{hashlib.sha256(b'not a zip').hexdigest()}"},
        )
        self.assertEqual(self.twirp_error(resp), (400, "invalid_argument"))
        # One upload holds at most one artifact file; the proxy-facing limit refuses larger bodies.
        too_big = self.blob("put", url, b"x" * (artifact_store.FILE_LIMIT + 1))
        self.assertEqual(too_big.status_code, 413)
        # The per-attempt limit holds two full-size uploads.
        third = self.rpc(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "third", "version": 4})
        self.assertEqual(self.twirp_error(third), (412, "failed_precondition"))

    def test_errors_use_twirp_codes(self):
        token = self.producer.runtime_token
        self.assertEqual(self.twirp_error(self.rpc(None, "ListArtifacts", self.producer.ids)), (401, "unauthenticated"))
        transfer = self.rpc(self.producer.transfer_token, "ListArtifacts", self.producer.ids)
        self.assertEqual(self.twirp_error(transfer), (401, "unauthenticated"))
        self.assertEqual(
            self.twirp_error(self.rpc(token, "ListArtifacts", "x", content_type="application/protobuf")),
            (400, "malformed"),
        )
        self.assertEqual(self.twirp_error(self.rpc(token, "MigrateArtifact", {})), (404, "bad_route"))
        self.assertEqual(
            self.twirp_error(self.rpc(token, "CreateArtifact", {**self.producer.ids, "name": "dist", "version": 3})),
            (400, "invalid_argument"),
        )
        self.assertEqual(
            self.twirp_error(self.rpc(token, "CreateArtifact", {**self.producer.ids, "name": "a/b", "version": 4})),
            (400, "invalid_argument"),
        )
        unsupported = self.client.post(
            "/_actions/runtime/twirp/github.actions.results.api.v1.CacheService/GetCacheEntryDownloadURL",
            data="{}",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(self.twirp_error(unsupported), (404, "bad_route"))
        # Other runtime paths still answer with the M4 error for the runtime token.
        other = self.client.get("/_actions/runtime/results/x", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(other.status_code, 501)
        # A stopped job's token no longer works.
        self.producer.finish()
        self.assertEqual(self.twirp_error(self.rpc(token, "ListArtifacts", self.producer.ids)), (401, "unauthenticated"))


class ArtifactRerunTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    """A rerun reads the artifacts of jobs it reused from the earlier attempt."""

    # Borrowed through the module so the rerun test class is not collected a second time here.
    started = reruns.ActionsM5RerunTests.started
    drain = reruns.ActionsM5RerunTests.drain
    rerun = reruns.ActionsM5RerunTests.rerun

    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()
        self.scopes = (f"sc-{n}" for n in itertools.count())
        self.alex = get_user_model().objects.get(username="alex")

    def test_a_rerun_reads_artifacts_from_reused_jobs(self):
        first = self.started({".github/workflows/art.yml": WORKFLOW}, "art.yml")
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            producer = Running(self, next(self.scopes))
            if producer.job.job_id != "produce":
                producer.finish()
                producer = Running(self, next(self.scopes))
            self.assertEqual(producer.job.job_id, "produce")
            _url, finalized = self.upload(producer)
            producer.finish()
        self.drain()
        resp = self.rerun(first, jobs=["consume"])
        self.assertEqual(resp.status_code, 200, resp.content)
        second = ActionAttempt.objects.filter(run_id=first.run_id).order_by("-attempt_number").first()
        self.assertEqual(self.rows(second, "produce")[0].reused_from_id, producer.job.pk)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            consumer = Running(self, next(self.scopes))
            self.assertEqual((consumer.job.job_id, consumer.job.attempt_id), ("consume", second.pk))
            listed = self.ok(consumer.runtime_token, "ListArtifacts", consumer.ids)["artifacts"]
            self.assertEqual([(a["database_id"], a["workflow_job_run_backend_id"]) for a in listed], [(finalized["artifact_id"], str(producer.job.pk))])
            signed = self.ok(
                consumer.runtime_token, "GetSignedArtifactURL", {**producer.ids, "name": "dist"}
            )["signed_url"]
            self.assertEqual(self.blob("get", signed).content, ZIP)
            # The rerun attempt may reuse the name; its upload shadows the earlier one.
            new_body = archive(("color.txt", b"red\n"))
            _url, newer = self.upload(consumer, body=new_body)
            names = self.ok(consumer.runtime_token, "ListArtifacts", consumer.ids)["artifacts"]
            self.assertEqual([a["database_id"] for a in names], [newer["artifact_id"]])
        self.assertTrue(JobAttempt.objects.filter(job=consumer.job).exists())
