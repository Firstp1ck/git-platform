"""M6 item 33: the artifact v4 Twirp service and signed blob transfers."""

import base64
import hashlib
import itertools
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote, urlsplit

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store
from hosting.actions import artifact_rpc
from hosting.models import ActionAttempt, ActionJob, JobAttempt, RunArtifact

from . import test_actions_m5 as m5
from . import test_actions_m5_reruns as reruns
from .test_actions_m6_artifacts import archive
from .test_landing import LandingCase
from .test_reviews import key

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

# M5 item 29: a partial rerun whose kept producer left an artifact the selected job reads.
PRODUCE_CONSUME = """name: Produce and consume
on:
  workflow_dispatch:
jobs:
  produce:
    runs-on: ubuntu-latest
    outputs:
      v: ${{ steps.s.outputs.v }}
    steps:
      - id: s
        run: echo v=7 >> "$GITHUB_OUTPUT"
  consume:
    needs: produce
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ needs.produce.outputs.v }}"
"""

# The results clients resolve this absolute path against ACTIONS_RESULTS_URL.
SERVICE = "/twirp/github.actions.results.api.v1.ArtifactService/"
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
        self.github_token = permit.json()["grants"]["github_token"]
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

    def finish(self, exit_code=0):
        for step in self.claimed["plan"]["steps"]:
            self.observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            self.observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": exit_code})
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
        suffix = self.blob("get", signed, HTTP_RANGE="bytes=-3")
        self.assertEqual(
            (suffix.status_code, suffix.content, suffix["Content-Range"]),
            (206, ZIP[-3:], f"bytes {len(ZIP) - 3}-{len(ZIP) - 1}/{len(ZIP)}"),
        )
        whole = self.blob("get", signed, HTTP_RANGE=f"bytes=-{len(ZIP) + 10}")
        self.assertEqual((whole.status_code, whole.content), (206, ZIP))
        self.assertEqual(self.blob("get", signed, HTTP_RANGE="bytes=-0").status_code, 416)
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

    def test_version_7_uploads_one_file_unzipped_and_serves_its_media_type(self):
        """upload-artifact v7 with archive: false sends version 7 and the file's media type;
        download-artifact v8 unzips only a zip Content-Type and checks the digest of the raw file."""
        body = b"plain report\n"
        create = {**self.producer.ids, "name": "report.txt", "version": 7, "mime_type": "Text/Plain"}
        url = self.ok(self.producer.runtime_token, "CreateArtifact", create)["signed_upload_url"]
        self.assertEqual(self.blob("put", url, body).status_code, 201)
        finalized = self.ok(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {
                **self.producer.ids,
                "name": "report.txt",
                "size": str(len(body)),
                "hash": f"sha256:{hashlib.sha256(body).hexdigest()}",
            },
        )
        row = RunArtifact.objects.get(pk=int(finalized["artifact_id"]))
        self.assertEqual(row.reservation.content_type, "text/plain")
        # A version 7 zip, with the type given or left out, is still verified as an archive.
        for name, extra in (("zipped", {"mime_type": {"value": "application/zip"}}), ("bare", {})):
            with self.subTest(name=name):
                self.upload_v7(self.producer, name, extra)
        created = self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "fake", "version": 7})
        self.assertEqual(self.blob("put", created["signed_upload_url"], body).status_code, 201)
        resp = self.rpc(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {**self.producer.ids, "name": "fake", "size": str(len(body)), "hash": f"sha256:{hashlib.sha256(body).hexdigest()}"},
        )
        self.assertEqual(self.twirp_error(resp), (400, "invalid_argument"))
        self.producer.finish()

        consumer = self.next_job("consume")
        signed = self.ok(
            consumer.runtime_token,
            "GetSignedArtifactURL",
            {**self.producer.ids, "name": "report.txt"},
        )["signed_url"]
        download = self.blob("get", signed)
        self.assertEqual((download.status_code, download.content, download["Content-Type"]), (200, body, "text/plain"))
        # Review round 1 (Sol, at 1d1a026): v8 names a raw file from the disposition, and a
        # browser opening the signed URL must get a sandboxed download, not a page.
        self.assertEqual(
            (download["Content-Disposition"], download["Content-Security-Policy"], download["X-Content-Type-Options"]),
            ("attachment; filename=\"report.txt\"; filename*=UTF-8''report.txt", "sandbox; default-src 'none'", "nosniff"),
        )
        zipped = self.ok(consumer.runtime_token, "GetSignedArtifactURL", {**self.producer.ids, "name": "zipped"})
        head = self.blob("head", zipped["signed_url"])
        self.assertEqual((head["Content-Type"], head["Content-Disposition"]), (
            "application/zip", "attachment; filename=\"zipped.zip\"; filename*=UTF-8''zipped.zip"
        ))

    def upload_v7(self, running, name, extra):
        created = self.ok(running.runtime_token, "CreateArtifact", {**running.ids, "name": name, "version": 7, **extra})
        self.assertEqual(self.blob("put", created["signed_upload_url"], ZIP).status_code, 201)
        self.ok(
            running.runtime_token,
            "FinalizeArtifact",
            {**running.ids, "name": name, "size": str(len(ZIP)), "hash": f"sha256:{hashlib.sha256(ZIP).hexdigest()}"},
        )

    def test_zip_aliases_are_verified_as_archives(self):
        """Review round 1 (Sol, at 1d1a026): the downloader extracts these types too."""
        body = b"not a zip"
        for alias in ("application/x-zip-compressed", "Application/Zip-Compressed"):
            with self.subTest(alias=alias):
                name = alias.split("/")[1].lower()
                create = {**self.producer.ids, "name": name, "version": 7, "mime_type": alias}
                url = self.ok(self.producer.runtime_token, "CreateArtifact", create)["signed_upload_url"]
                reservation = artifact_rpc.ArtifactReservation.objects.get(job=self.producer.job, name=name)
                self.assertEqual(reservation.content_type, "application/zip")
                self.assertEqual(self.blob("put", url, body).status_code, 201)
                resp = self.rpc(
                    self.producer.runtime_token,
                    "FinalizeArtifact",
                    {**self.producer.ids, "name": name, "size": str(len(body)), "hash": f"sha256:{hashlib.sha256(body).hexdigest()}"},
                )
                self.assertEqual(self.twirp_error(resp), (400, "invalid_argument"))
                # A refused upload still holds the per-file limit of the run's quota.
                artifact_store.abandon(reservation)
        # A row that kept an alias, as a direct write could leave it, is still checked as an archive.
        kept = artifact_store.reserve(self.producer.job, "kept", 64, content_type="application/x-zip-compressed")
        artifact_store.append(kept, 0, body)
        resp = self.rpc(
            self.producer.runtime_token,
            "FinalizeArtifact",
            {**self.producer.ids, "name": "kept", "size": str(len(body)), "hash": f"sha256:{hashlib.sha256(body).hexdigest()}"},
        )
        self.assertEqual(self.twirp_error(resp), (400, "invalid_argument"))

    def test_download_names_are_encoded(self):
        self.assertEqual(
            artifact_rpc.attachment('résumé; "1".txt'),
            "attachment; filename=\"r_sum__ _1_.txt\"; filename*=UTF-8''r%C3%A9sum%C3%A9%3B%20%221%22.txt",
        )

    def test_create_refuses_versions_and_media_types_it_cannot_serve(self):
        for extra in (
            {"version": 4, "mime_type": "text/plain"},
            {"version": "7"},
            {"version": True},
            {"version": 4.0},
            {"version": 5},
            {"version": 7, "mime_type": "text/plain; charset=utf-8"},
            {"version": 7, "mime_type": "text"},
            {"version": 7, "mime_type": "text/plain/x"},
            {"version": 7, "mime_type": "-text/plain"},
            {"version": 7, "mime_type": "text/pl\u0000ain"},
            {"version": 7, "mime_type": "a" * 64 + "/plain"},
            {"version": 7, "mime_type": 5},
        ):
            with self.subTest(extra=extra):
                resp = self.rpc(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "dist", **extra})
                self.assertEqual(self.twirp_error(resp), (400, "invalid_argument"))
        self.assertFalse(artifact_rpc.ArtifactReservation.objects.filter(job=self.producer.job).exists())
        longest = "a" * 63 + "/" + "b" * 63
        self.ok(self.producer.runtime_token, "CreateArtifact", {**self.producer.ids, "name": "x", "version": 7, "mime_type": longest})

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
        # The service lives at the absolute path only; the prefixed spelling is an unsupported runtime path.
        prefixed = self.client.post(
            "/_actions/runtime" + SERVICE + "ListArtifacts",
            data=json.dumps(self.producer.ids),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(prefixed.status_code, 501)
        unsupported = self.client.post(
            "/twirp/github.actions.results.api.v1.UnknownService/GetSomething",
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


class ArtifactUpgradeTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.attempt, self.token = self.start(WORKFLOW)
        first, second = Running(self, "m6-up-1"), Running(self, "m6-up-2")
        self.jobs = [first.job, second.job]

    def test_0029_waits_for_open_uploads_that_share_a_name_in_one_attempt(self):
        """Two jobs of one attempt could each hold a name under 0028; 0029 makes names attempt-wide."""
        data = self.enterContext(tempfile.TemporaryDirectory())
        database = os.path.join(data, "platform.sqlite3")
        with sqlite3.connect(database) as db:
            db.executescript("\n".join(connection.connection.iterdump()))
        os.chmod(database, 0o600)

        def migrate(target):
            return subprocess.run(
                [sys.executable, "-B", "manage.py", "migrate", "hosting", target, "--noinput", "--verbosity=0"],
                env={**os.environ, "GIT_PLATFORM_DATA": data},
                capture_output=True,
                timeout=60,
            )

        self.assertEqual(migrate("0028").returncode, 0)
        now = timezone.now()
        with sqlite3.connect(database) as db:
            for n, job in enumerate(self.jobs, start=1):
                db.execute(
                    "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)"
                    " VALUES(?,?,'same',?,1,'open',?,?)",
                    (job.repo_id, job.pk, str(n) * 32, now.isoformat(), (now + timedelta(hours=1)).isoformat()),
                )
        with sqlite3.connect(database) as db:
            before = list(db.iterdump())
        refused = migrate("0029")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"Cannot apply 0029_actions_m6_artifact_rpc while an open artifact upload", refused.stderr)
        with sqlite3.connect(database) as db:
            self.assertEqual(list(db.iterdump()), before)
            # Once one of them closes, the upgrade proceeds.
            db.execute("UPDATE hosting_artifactreservation SET state='abandoned', closed_at=? WHERE token=?", (now.isoformat(), "1" * 32))
        self.assertEqual(migrate("0029").returncode, 0)


MATRIX = """name: Matrix artifacts
on:
  workflow_dispatch:
jobs:
  cells:
    strategy:
      matrix:
        n: [1, 2]
    runs-on: ubuntu-latest
    steps:
      - run: echo cell
  gather:
    needs: cells
    runs-on: ubuntu-latest
    steps:
      - run: echo gather
"""


class ArtifactMatrixTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.attempt, self.token = self.start(MATRIX)

    def test_a_matrix_cell_reads_its_own_artifacts_not_its_siblings(self):
        first, second = Running(self, "m6-matrix-1"), Running(self, "m6-matrix-2")
        self.assertEqual((first.job.job_id, second.job.job_id), ("cells", "cells"))
        self.assertNotEqual(first.job.pk, second.job.pk)
        _url, finalized = self.upload(first, "cell-one")
        self.assertEqual([a["name"] for a in self.ok(first.runtime_token, "ListArtifacts", first.ids)["artifacts"]], ["cell-one"])
        # The sibling shares the logical job ID but neither lists nor signs the other cell's artifact.
        self.assertEqual(self.ok(second.runtime_token, "ListArtifacts", second.ids)["artifacts"], [])
        refused = self.rpc(second.runtime_token, "GetSignedArtifactURL", {**first.ids, "name": "cell-one"})
        self.assertEqual(self.twirp_error(refused), (404, "not_found"))
        # A job that needs the matrix reads every cell.
        first.finish()
        second.finish()
        gather = Running(self, "m6-matrix-3")
        self.assertEqual(gather.job.job_id, "gather")
        listed = self.ok(gather.runtime_token, "ListArtifacts", gather.ids)["artifacts"]
        self.assertEqual([a["database_id"] for a in listed], [finalized["artifact_id"]])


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

    def test_a_rerun_after_a_visibility_change_cannot_read_reused_artifacts(self):
        first = self.started({".github/workflows/art.yml": WORKFLOW}, "art.yml")
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            producer = Running(self, next(self.scopes))
            if producer.job.job_id != "produce":
                producer.finish()
                producer = Running(self, next(self.scopes))
            self.assertEqual(producer.job.job_id, "produce")
            self.upload(producer)
            producer.finish()
        self.drain()
        resp = self.owner.post(
            f"/api/v1/repos/{self.repo_row.pk}/visibility",
            json.dumps(
                {
                    "visibility": "public",
                    "confirm": f"{self.repo_row.owner.username}/{self.repo_row.name}",
                    "request_id": key(),
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.rerun(first, jobs=["consume"]).status_code, 200)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            consumer = Running(self, next(self.scopes))
            self.assertEqual(consumer.job.job_id, "consume")
            # `produce` ran while the repository was private; its bytes stay with that audience.
            self.assertEqual(self.ok(consumer.runtime_token, "ListArtifacts", consumer.ids)["artifacts"], [])
            refused = self.rpc(consumer.runtime_token, "GetSignedArtifactURL", {**producer.ids, "name": "dist"})
            self.assertEqual(refused.status_code, 404)

    def read_dist(self, consumer, producer):
        """What `consumer` gets for the producer's `dist`: the listed IDs, the signed URL status
        and the downloaded bytes (None when no URL was issued)."""
        listed = self.ok(consumer.runtime_token, "ListArtifacts", consumer.ids)["artifacts"]
        resp = self.rpc(consumer.runtime_token, "GetSignedArtifactURL", {**producer.ids, "name": "dist"})
        body = None
        if resp.status_code == 200:
            body = self.blob("get", resp.json()["signed_url"]).content
        return [a["database_id"] for a in listed], resp.status_code, body

    def test_a_partial_rerun_after_its_upstream_artifact_expired(self):
        """Characterizes item 29's expired dependency: the M5 scope asks for a full rerun when a kept
        dependency expired. Data expiry is separated from URL and grant expiry by giving the artifact
        service its own clock; the grant and the reused outputs keep the real one. Admission is
        recorded either way and expired bytes must never be served."""
        first = self.started({".github/workflows/pc.yml": PRODUCE_CONSUME}, "pc.yml")
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            producer = Running(self, next(self.scopes))
            self.assertEqual(producer.job.job_id, "produce")
            _url, finalized = self.upload(producer)
            for step in producer.claimed["plan"]["steps"]:
                producer.observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
                producer.observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
            producer.observe("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
            producer.observe("complete", {"job_outputs": {"v": "7"}})
            # The job selected later read the artifact as its input in the original attempt.
            original = Running(self, next(self.scopes))
            self.assertEqual(original.job.job_id, "consume")
            self.assertEqual(self.read_dist(original, producer), ([finalized["artifact_id"]], 200, ZIP))
            original.finish()
        first.refresh_from_db()
        self.assertEqual(first.status, "succeeded")
        row = RunArtifact.objects.get(pk=int(finalized["artifact_id"]))
        expired_clock = SimpleNamespace(now=lambda: row.expires_at + timedelta(seconds=1))

        # While the artifact is live, the rerun keeps `produce` and its copy is readable.
        self.assertEqual(self.rerun(first, jobs=["consume"]).status_code, 200)
        second = ActionAttempt.objects.filter(run_id=first.run_id).order_by("-attempt_number").first()
        self.assertEqual(self.rows(second, "produce")[0].reused_from_id, producer.job.pk)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            consumer = Running(self, next(self.scopes))
            self.assertEqual((consumer.job.job_id, consumer.job.attempt_id), ("consume", second.pk))
            self.assertEqual(self.read_dist(consumer, producer), ([finalized["artifact_id"]], 200, ZIP))
            signed = self.ok(consumer.runtime_token, "GetSignedArtifactURL", {**producer.ids, "name": "dist"})["signed_url"]

            # URL expiry: the artifact is still live, only this URL's ten minutes have passed.
            url_clock = SimpleNamespace(now=lambda: timezone.now() + artifact_rpc.DOWNLOAD_TTL + timedelta(seconds=5))
            with patch.object(artifact_rpc, "timezone", url_clock):
                stale_url = self.blob("get", signed)
            self.assertEqual((stale_url.status_code, stale_url["x-ms-error-code"]), (403, "AuthenticationFailed"))
            self.assertLess(url_clock.now(), row.expires_at)

            # Data expiry: the same live grant authenticates, but the expired copy is neither listed,
            # nor signed, nor downloadable through a URL issued before it expired.
            with patch.object(artifact_rpc, "timezone", expired_clock):
                self.assertEqual(self.read_dist(consumer, producer), ([], 404, None))
                late = self.rpc(consumer.runtime_token, "GetSignedArtifactURL", {**producer.ids, "name": "dist"})
                self.assertEqual(self.twirp_error(late), (404, "not_found"))
            consumer.job.refresh_from_db()
            self.assertEqual(consumer.job.status, "running")
            # Unrelated outputs: the reused producer's outputs reach the rerun regardless.
            self.assertEqual(consumer.claimed["plan"]["needs"]["produce"]["outputs"], {"v": "7"})
            consumer.finish()

        # The retention sweep then removes the expired bytes for good.
        stored = artifact_store.installed_path(row.reservation)
        self.assertTrue(stored.exists())
        with patch.object(artifact_store, "timezone", expired_clock):
            self.assertFalse(artifact_store.purge(self.repo_row))
        row.refresh_from_db()
        self.assertTrue(row.purged)
        self.assertFalse(stored.exists())

        # Admission after the required artifact is gone. The scope asks for a full rerun; the
        # scheduler records no artifact dependencies, so this documents whichever answer it gives.
        third = self.rerun(first, jobs=["consume"])
        if third.status_code == 409:
            self.assertEqual(third.json()["code"], "actions_rerun_requires_full")
            return
        self.assertEqual(third.status_code, 200, third.content)
        latest = ActionAttempt.objects.filter(run_id=first.run_id).order_by("-attempt_number").first()
        self.assertEqual(latest.attempt_number, 3)
        self.assertEqual(self.rows(latest, "produce")[0].reused_from_id, producer.job.pk)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            admitted = Running(self, next(self.scopes))
            self.assertEqual((admitted.job.job_id, admitted.job.attempt_id), ("consume", latest.pk))
            # At access the real clock now agrees: nothing to read, and the grant still works.
            self.assertEqual(self.read_dist(admitted, producer), ([], 404, None))
            self.assertEqual(admitted.claimed["plan"]["needs"]["produce"]["outputs"], {"v": "7"})
            admitted.finish()
