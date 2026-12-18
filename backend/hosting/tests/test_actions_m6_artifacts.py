"""M6 item 32: one artifact store for native runs and Actions jobs."""

import fcntl
import hashlib
import io
import os
import stat
import threading
import time
import warnings
import zipfile
from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, OperationalError, connection, transaction
from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store, artifacts
from hosting.actions import workers as actions_workers
from hosting.errors import Problem
from hosting.models import ActionJob, ArtifactReservation, RunArtifact

from . import test_actions_m5 as m5
from .test_landing import LandingCase

ONE_JOB = """name: Upload
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
"""

BODY = b"\x00\xffupload\x80" * 10


def digest(body):
    return hashlib.sha256(body).hexdigest()


def archive(*entries, **options):
    """A zip of (name, bytes) entries; an entry may be a ZipInfo for unusual attributes."""
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buffer, "w", **options) as out:
            for name, body in entries:
                out.writestr(name, body)
    return buffer.getvalue()


class ArtifactStoreTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.attempt, self.token = self.start(ONE_JOB)
        self.claimed = self.poll(self.token, "m6-upload")
        self.sequence = iter(range(1, 1000))
        cid = self.claimed["claim_id"]
        permit = self.sup_post(self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"})
        self.assertEqual(permit.status_code, 200, permit.content)
        self.observe_kind("launch_ack", {"permit_id": permit.json()["permit_id"]})
        self.job = ActionJob.objects.get(attempt=self.attempt)
        self.assertEqual(self.job.status, "running")

    def observe_kind(self, kind, payload):
        cid = self.claimed["claim_id"]
        n = next(self.sequence)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": n,
                    "message_id": f"{cid}-{n}",
                    "kind": kind,
                    "job_digest": self.claimed["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": "m6-upload",
                    "payload": payload,
                },
            )
        self.assertEqual(resp.status_code, 200, resp.content)

    def stop_job(self):
        for step in self.claimed["plan"]["steps"]:
            self.observe_kind("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            self.observe_kind("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
        self.observe_kind("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        self.observe_kind("complete", {})
        self.job.refresh_from_db()
        self.assertNotEqual(self.job.status, "running")

    def upload(self, name="dist", body=BODY, *, max_size=None, finalize=True, is_archive=False):
        reservation = artifact_store.reserve(self.job, name, max_size or len(body))
        half = len(body) // 2
        self.assertEqual(artifact_store.append(reservation, 0, body[:half]), half)
        self.assertEqual(artifact_store.append(reservation, half, body[half:]), len(body))
        if not finalize:
            return reservation
        return artifact_store.finalize(reservation, size=len(body), sha256=digest(body), archive=is_archive)

    def problem(self, call, *args, **kwargs):
        with self.assertRaises(Problem) as caught:
            call(*args, **kwargs)
        return caught.exception.status, caught.exception.code

    def test_upload_installs_a_private_immutable_file_and_reads_back(self):
        row = self.upload()
        reservation = ArtifactReservation.objects.get(pk=row.reservation_id)
        self.assertEqual((reservation.state, row.filename, row.size, row.step), ("finalized", "dist", len(BODY), ""))
        self.assertIsNone(row.run_id)
        installed = artifact_store.installed_path(reservation)
        info = installed.lstat()
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o400)
        self.assertFalse(artifact_store.staged_path(reservation).exists())
        for directory in (installed.parent, installed.parent.parent / "staging", installed.parent.parent):
            self.assertEqual(stat.S_IMODE(directory.lstat().st_mode), 0o700)
        self.assertEqual(artifact_store.read(row).content, BODY)
        # Native listings and promotion stay keyed on native runs.
        self.assertFalse(artifacts.rows(self.repo_row).filter(pk=row.pk).exists())

    def test_staged_bytes_must_match_the_claimed_length_and_digest(self):
        reservation = self.upload(finalize=False)
        self.assertEqual(
            self.problem(artifact_store.finalize, reservation, size=len(BODY) - 1, sha256=digest(BODY), archive=False),
            (400, "invalid_input"),
        )
        self.assertEqual(
            self.problem(artifact_store.finalize, reservation, size=len(BODY), sha256=digest(b"other"), archive=False),
            (400, "invalid_input"),
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.state, "open")
        self.assertTrue(artifact_store.staged_path(reservation).exists())
        row = artifact_store.finalize(reservation, size=len(BODY), sha256=digest(BODY), archive=False)
        self.assertEqual(row.sha256, digest(BODY))

    def test_appends_are_sequential_bounded_and_end_with_the_upload(self):
        reservation = artifact_store.reserve(self.job, "dist", 8)
        self.assertEqual(self.problem(artifact_store.append, reservation, 4, b"late"), (409, "artifact_offset"))
        self.assertEqual(artifact_store.append(reservation, 0, b"1234"), 4)
        self.assertEqual(self.problem(artifact_store.append, reservation, 0, b"1234"), (409, "artifact_offset"))
        self.assertEqual(self.problem(artifact_store.append, reservation, 4, b"56789"), (400, "invalid_input"))
        self.assertEqual(self.problem(artifact_store.append, reservation, 4, b""), (400, "invalid_input"))
        artifact_store.finalize(reservation, size=4, sha256=digest(b"1234"), archive=False)
        self.assertEqual(self.problem(artifact_store.append, reservation, 4, b"5"), (409, "artifact_upload_closed"))

    def test_state_checks_and_file_work_share_one_write_transaction(self):
        # Review round 1 (Sol, at e6feae5): a finalize or abandon that ran between another
        # request's state check and its file work let an abandoned upload gain bytes and a losing
        # finalize delete the winner's file. With SQLite's IMMEDIATE transactions, doing both
        # inside one store transaction makes every other writer wait.
        depths = []
        entry = len(connection.savepoint_ids)

        def recording(real):
            def call(*args):
                depths.append(len(connection.savepoint_ids) - entry)
                return real(*args)

            return call

        reservation = artifact_store.reserve(self.job, "dist", 8)
        with patch.object(artifact_store.os, "pwrite", side_effect=recording(os.pwrite)):
            artifact_store.append(reservation, 0, b"1234")
        with patch.object(artifact_store.os, "rename", side_effect=recording(os.rename)):
            artifact_store.finalize(reservation, size=4, sha256=digest(b"1234"), archive=False)
        self.assertEqual(len(depths), 2)
        self.assertTrue(all(depth > 0 for depth in depths), depths)

    def test_a_losing_finalize_or_append_leaves_the_winners_files(self):
        reservation = self.upload(finalize=False)
        stale = ArtifactReservation.objects.get(pk=reservation.pk)
        row = artifact_store.finalize(reservation, size=len(BODY), sha256=digest(BODY), archive=False)
        self.assertEqual(
            self.problem(artifact_store.finalize, stale, size=len(BODY), sha256=digest(BODY), archive=False),
            (409, "artifact_upload_closed"),
        )
        self.assertEqual(self.problem(artifact_store.append, stale, 0, b"x"), (409, "artifact_upload_closed"))
        self.assertFalse(artifact_store.staged_path(reservation).exists())
        self.assertEqual(artifact_store.read(row).content, BODY)

        # A refusal raised after installation keeps the installed file for a retry or the sweep.
        second = self.upload("second", finalize=False)
        closed = Problem(409, "artifact_upload_closed", "This upload is no longer open.")
        with patch.object(RunArtifact.objects, "create", side_effect=closed):
            self.assertEqual(
                self.problem(artifact_store.finalize, second, size=len(BODY), sha256=digest(BODY), archive=False),
                (409, "artifact_upload_closed"),
            )
        self.assertTrue(artifact_store.installed_path(second).exists())

    def test_an_abandoned_upload_gains_no_file(self):
        reservation = artifact_store.reserve(self.job, "dist", 8)
        artifact_store.abandon(reservation)
        self.assertEqual(self.problem(artifact_store.append, reservation, 0, b"1234"), (409, "artifact_upload_closed"))
        staged = settings.DATA / "artifacts" / str(reservation.repo_id) / "staging" / reservation.token
        self.assertFalse(os.path.lexists(staged))

    def test_names_sizes_and_running_jobs_are_checked(self):
        for name in ("", " dist", "a/b", "a\\b", "a:b", "a\x00b", "a\nb", "x" * 121, "a\ud800"):
            with self.subTest(name=name):
                self.assertEqual(self.problem(artifact_store.reserve, self.job, name, 8), (400, "invalid_input"))
        for size in (0, artifact_store.FILE_LIMIT + 1, True, 1.0):
            with self.subTest(size=size):
                self.assertEqual(self.problem(artifact_store.reserve, self.job, "dist", size), (400, "invalid_input"))
        first = artifact_store.reserve(self.job, "dist", 8)
        self.assertEqual(self.problem(artifact_store.reserve, self.job, "dist", 8), (409, "artifact_name_taken"))
        self.assertTrue(artifact_store.abandon(first))
        self.assertFalse(artifact_store.abandon(first))
        artifact_store.reserve(self.job, "dist", 8)
        self.stop_job()
        self.assertEqual(self.problem(artifact_store.reserve, self.job, "other", 8), (409, "artifact_job_not_running"))

    def test_open_reservations_count_against_the_quotas(self):
        limit = artifact_store.FILE_LIMIT
        with override_settings(ARTIFACT_BYTES=limit + 10):
            held = artifact_store.reserve(self.job, "a", limit)
            self.assertEqual(self.problem(artifact_store.reserve, self.job, "b", 11), (409, "artifact_quota"))
            artifact_store.reserve(self.job, "b", 10)
            self.assertEqual(artifact_store._usage(self.repo_row), (2, limit + 10))
            artifact_store.abandon(held)
            self.assertEqual(artifact_store._usage(self.repo_row), (1, 10))
        # The per-run limit counts per attempt: two full files fit, a third byte does not.
        artifact_store.reserve(self.job, "c", limit)
        artifact_store.reserve(self.job, "d", limit - 10)
        self.assertEqual(self.problem(artifact_store.reserve, self.job, "e", 1), (409, "artifact_quota"))
        with patch.object(artifact_store, "MAX_FILES", 3):
            self.assertEqual(self.problem(artifact_store.reserve, self.job, "f", 1), (409, "artifact_quota"))

    def test_finalize_refuses_after_the_job_stops_and_removes_its_file(self):
        reservation = self.upload(finalize=False)
        self.stop_job()
        self.assertEqual(
            self.problem(artifact_store.finalize, reservation, size=len(BODY), sha256=digest(BODY), archive=False),
            (409, "artifact_upload_closed"),
        )
        self.assertFalse(RunArtifact.objects.filter(reservation=reservation).exists())

    def test_a_failed_commit_retries_from_the_installed_file(self):
        reservation = self.upload(finalize=False)
        with patch.object(RunArtifact.objects, "create", side_effect=OperationalError("database is locked")):
            with self.assertRaises(OperationalError):
                artifact_store.finalize(reservation, size=len(BODY), sha256=digest(BODY), archive=False)
        reservation.refresh_from_db()
        self.assertEqual(reservation.state, "open")
        self.assertFalse(artifact_store.staged_path(reservation).exists())
        self.assertTrue(artifact_store.installed_path(reservation).exists())
        row = artifact_store.finalize(reservation, size=len(BODY), sha256=digest(BODY), archive=False)
        self.assertEqual(artifact_store.read(row).content, BODY)

    def test_archives_are_inspected_without_unpacking(self):
        good = archive(("dist/app.js", b"x" * 100), ("dist/", b""), ("README", b"r"), compression=zipfile.ZIP_DEFLATED)
        row = self.upload("good", good, is_archive=True)
        self.assertEqual(row.size, len(good))

        link = zipfile.ZipInfo("link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        overlapping = bytearray(archive(("a", b"a" * 50), ("b", b"b" * 50)))
        second = overlapping.index(b"PK\x01\x02", overlapping.index(b"PK\x01\x02") + 1)
        overlapping[second + 42 : second + 46] = b"\x00\x00\x00\x00"
        cases = {
            "not a zip": b"plain bytes",
            "absolute": archive(("/etc/passwd", b"x")),
            "parent": archive(("a/../../x", b"x")),
            "dot": archive(("a/./x", b"x")),
            "empty segment": archive(("a//x", b"x")),
            "backslash": archive(("a\\x", b"x")),
            "drive": archive(("C:x", b"x")),
            "symlink": archive((link, b"/etc/passwd")),
            "duplicate": archive(("x", b"1"), ("x", b"2")),
            "overlapping": bytes(overlapping),
        }
        for label, body in cases.items():
            with self.subTest(label):
                with self.assertRaises(Problem):
                    artifact_store.inspect_archive(io.BytesIO(body), len(body))
        with patch.object(artifact_store, "ARCHIVE_ENTRIES", 2):
            with self.assertRaises(Problem):
                artifact_store.inspect_archive(io.BytesIO(good), len(good))
        with patch.object(artifact_store, "ARCHIVE_BYTES", 100):
            with self.assertRaises(Problem):
                artifact_store.inspect_archive(io.BytesIO(good), len(good))

        # A refused archive leaves the upload open so the client can abandon or retry it.
        unsafe = cases["parent"]
        reservation = self.upload("unsafe", unsafe, finalize=False)
        self.assertEqual(
            self.problem(artifact_store.finalize, reservation, size=len(unsafe), sha256=digest(unsafe), archive=True),
            (400, "invalid_input"),
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.state, "open")

    def test_storage_must_stay_private(self):
        reservation = artifact_store.reserve(self.job, "dist", 8)
        artifact_store.append(reservation, 0, b"1")
        directory = artifact_store.staged_path(reservation).parent
        directory.chmod(0o755)
        try:
            self.assertEqual(self.problem(artifact_store.append, reservation, 1, b"2"), (503, "service_unavailable"))
        finally:
            directory.chmod(0o700)
        staged = artifact_store.staged_path(reservation)
        staged.unlink()
        staged.symlink_to(directory / "elsewhere")
        self.assertEqual(self.problem(artifact_store.append, reservation, 0, b"1"), (503, "service_unavailable"))

    def test_reconcile_closes_stale_uploads_and_sweeps_orphans(self):
        expired = artifact_store.reserve(self.job, "expired", 8, ttl=timedelta(seconds=1))
        artifact_store.append(expired, 0, b"1")
        busy = artifact_store.reserve(self.job, "busy", len(BODY))
        artifact_store.append(busy, 0, BODY)
        # An installed file of an open reservation may be a finalize in progress.
        installed = artifact_store.installed_path(busy, create=True)
        installed.write_bytes(BODY)
        done = self.upload("done")
        repo_dir = installed.parent.parent
        orphans = [repo_dir / "staging" / ("1" * 32), repo_dir / "actions" / ("2" * 32)]
        for orphan in orphans:
            orphan.write_bytes(b"left over")
        later = timezone.now() + timedelta(seconds=5)
        with patch.object(artifact_store.timezone, "now", return_value=later):
            summary = actions_workers.reconcile()
        self.assertEqual(summary["artifact_uploads"], 3)
        expired.refresh_from_db()
        self.assertEqual(expired.state, "abandoned")
        self.assertFalse(artifact_store.staged_path(expired).exists())
        self.assertFalse(any(orphan.exists() for orphan in orphans))
        self.assertTrue(installed.exists())
        self.assertTrue(artifact_store.staged_path(busy).exists())
        self.assertEqual(artifact_store.read(done).content, BODY)

        # Once the job stops, its open uploads close too.
        self.stop_job()
        summary = actions_workers.reconcile()
        self.assertEqual(summary["artifact_uploads"], 1)
        busy.refresh_from_db()
        self.assertEqual(busy.state, "abandoned")
        self.assertFalse(installed.exists())

    def test_reconcile_never_waits_for_a_file_lock(self):
        # Review round 1 (Sol, at e6feae5): cleanup took a blocking lock and overran its deadline.
        reservation = artifact_store.reserve(self.job, "busy", 8)
        artifact_store.append(reservation, 0, b"abcd")
        staged = artifact_store.staged_path(reservation)
        ready, release = threading.Event(), threading.Event()

        def hold():
            with staged.open("rb") as stream:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                ready.set()
                release.wait(2)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            self.assertTrue(ready.wait(2))
            started = time.monotonic()
            with patch.object(artifact_store.timezone, "now", return_value=reservation.expires_at + timedelta(seconds=1)):
                artifact_store.reconcile(repo=self.repo_row, deadline=started + 0.05)
            elapsed = time.monotonic() - started
        finally:
            release.set()
            holder.join(timeout=3)
        self.assertLess(elapsed, 0.5)
        self.assertFalse(staged.exists())

    def test_successive_sweeps_resume_where_the_last_stopped(self):
        # Review round 1 (Sol, at e6feae5): each pass restarted at the same prefix, so live files
        # ahead of an orphan could hide it forever.
        for name in ("a", "b"):
            artifact_store.append(artifact_store.reserve(self.job, name, 8), 0, b"live")
        staging = artifact_store.staged_path(ArtifactReservation.objects.get(name="a")).parent
        orphan = staging / ("f" * 32)
        orphan.write_bytes(b"orphan")
        other = staging.parent.parent / "999" / "staging"
        with patch.object(artifact_store, "SWEEP_ENTRIES", 1):
            for _ in range(3):
                artifact_store.reconcile(repo=self.repo_row)
            self.assertFalse(orphan.exists())
            # A global sweep walks every repository in turn with its own cursor.
            other.mkdir(mode=0o700, parents=True)
            os.chmod(other.parent, 0o700)
            stray = other / ("e" * 32)
            stray.write_bytes(b"orphan")
            for _ in range(3):
                artifact_store.reconcile()
            self.assertFalse(stray.exists())
        self.assertEqual(len(list(staging.iterdir())), 2)

    def counted_listing(self, delay=0.0):
        """A scandir stand-in that records each entry read, optionally slowly."""
        read, real = [], os.scandir

        class Listing:
            def __init__(self, path):
                self.inner = real(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                for entry in self.inner:
                    read.append(entry.name)
                    time.sleep(delay)
                    yield entry

        return read, patch.object(artifact_store.os, "scandir", Listing)

    def test_a_sweep_reads_a_bounded_part_of_large_directories(self):
        # Review round 2 (Sol, at a380766): the sweep listed and sorted every directory before it
        # applied its entry budget, so work and memory grew with the whole tree.
        live = artifact_store.reserve(self.job, "live", 8)
        artifact_store.append(live, 0, b"live")
        staging = artifact_store.staged_path(live).parent
        orphans = [staging / f"{n:032x}" for n in range(1, 41)]
        for orphan in orphans:
            orphan.write_bytes(b"orphan")
        read, listing = self.counted_listing()
        with patch.object(artifact_store, "SWEEP_SCAN", 10), patch.object(artifact_store, "SWEEP_ENTRIES", 4):
            with listing:
                removed = artifact_store.reconcile(repo=self.repo_row)
            self.assertLessEqual(len(read), 11)
            self.assertTrue(0 < removed <= 4)
            # The read budget covers only part of the directory, yet passes still empty it.
            for _ in range(20):
                artifact_store.reconcile(repo=self.repo_row)
        self.assertFalse(any(orphan.exists() for orphan in orphans))
        self.assertTrue(artifact_store.staged_path(live).exists())

    def test_a_sweep_stops_reading_at_its_deadline(self):
        live = artifact_store.reserve(self.job, "live", 8)
        artifact_store.append(live, 0, b"live")
        staging = artifact_store.staged_path(live).parent
        for n in range(1, 601):
            (staging / f"{n:032x}").write_bytes(b"orphan")
        read, listing = self.counted_listing(delay=0.001)
        started = time.monotonic()
        with listing:
            artifact_store.reconcile(repo=self.repo_row, deadline=started + 0.05)
        self.assertLess(time.monotonic() - started, 0.3)
        self.assertLess(len(read), 200)

    def test_expired_actions_artifacts_are_purged_with_native_ones(self):
        row = self.upload()
        installed = artifact_store.installed_path(row.reservation)
        later = timezone.now() + timedelta(days=400)
        with patch.object(artifact_store.timezone, "now", return_value=later):
            self.assertFalse(artifact_store.purge(self.repo_row))
        row.refresh_from_db()
        self.assertTrue(row.purged)
        self.assertFalse(installed.exists())
        self.assertEqual(artifact_store._usage(self.repo_row), (0, 0))

    def test_sql_guards(self):
        reservation = artifact_store.reserve(self.job, "dist", 8)
        now = timezone.now()

        def refused(sql, params=()):
            with self.subTest(sql=" ".join(sql.split()[:4])), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(sql, params)

        sha = "a" * 64
        insert = (
            "INSERT INTO hosting_runartifact(run_id,reservation_id,space_id,step,filename,sha256,size,expires_at,purged)"
            " VALUES(%s,%s,NULL,%s,%s,%s,%s,%s,0)"
        )
        refused(insert, (None, reservation.pk, "", "other", sha, 4, now))  # wrong name
        refused(insert, (None, reservation.pk, "", "dist", sha, 9, now))  # past max_size
        refused(insert, (None, reservation.pk, "step", "dist", sha, 4, now))  # native step on an upload
        refused(insert, (None, reservation.pk, "", "dist", "A" * 64, 4, now))  # digest
        refused(insert, (None, None, "", "dist", sha, 4, now))  # no producer
        refused(
            "UPDATE hosting_artifactreservation SET state='finalized', closed_at=%s WHERE id=%s", (now, reservation.pk)
        )
        refused("UPDATE hosting_artifactreservation SET max_size=1 WHERE id=%s", (reservation.pk,))
        refused("UPDATE hosting_artifactreservation SET blocks='{}' WHERE id=%s", (reservation.pk,))  # not an array
        refused(
            "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at,blocks)"
            " VALUES(%s,%s,'fresh',%s,8,'open',%s,%s,'[[\"a\",1]]')",
            (self.repo_row.pk, self.job.pk, "d" * 32, now, now + timedelta(hours=1)),
        )  # blocks before any upload
        refused("DELETE FROM hosting_artifactreservation WHERE id=%s", (reservation.pk,))
        refused(
            "INSERT OR REPLACE INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)"
            " VALUES(%s,%s,'dist',%s,8,'open',%s,%s)",
            (self.repo_row.pk, self.job.pk, "b" * 32, now, now + timedelta(hours=1)),
        )
        refused(
            "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)"
            " VALUES(%s,%s,'x',%s,8,'open',%s,%s)",
            (self.repo_row.pk, self.job.pk, "B" * 32, now, now + timedelta(hours=1)),
        )

        typed = (
            "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at,"
            "content_type) VALUES(%s,%s,%s,%s,8,'open',%s,%s,%s)"
        )
        for n, bad in enumerate(
            (
                "text",
                "Text/plain",
                "text/plain; q=1",
                "text//plain",
                "text/plain/x",
                "-x/plain",
                "x/-plain",
                "/plain",
                "text/",
                "text/pl\x00ain",
                "a" * 64 + "/b",
                "a/" + "b" * 64,
                b"text/plain",
                7,
            )
        ):
            refused(typed, (self.repo_row.pk, self.job.pk, f"t{n}", f"{n:032x}", now, now + timedelta(hours=1), bad))
        for n, good in enumerate(("text/plain", "a" * 63 + "/" + "b" * 63, "application/vnd.x+json")):
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(typed, (self.repo_row.pk, self.job.pk, f"g{n}", f"{n:031x}f", now, now + timedelta(hours=1), good))
        refused("UPDATE hosting_artifactreservation SET content_type='text/html' WHERE id=%s", (reservation.pk,))
        self.assertEqual(ArtifactReservation.objects.get(pk=reservation.pk).content_type, artifact_store.ZIP_TYPE)

        row = self.upload("kept")
        refused(insert, (None, row.reservation_id, "", "kept", sha, len(BODY), now))  # second row
        # Review round 1 (Sol, at e6feae5): REPLACE on an existing id would displace that row.
        spare = artifact_store.reserve(self.job, "spare", 8)
        refused(
            "INSERT OR REPLACE INTO hosting_runartifact"
            "(id,run_id,reservation_id,space_id,step,filename,sha256,size,expires_at,purged)"
            " VALUES(%s,NULL,%s,NULL,'','spare',%s,4,%s,0)",
            (row.pk, spare.pk, sha, now),
        )
        self.assertTrue(RunArtifact.objects.filter(pk=row.pk, reservation_id=row.reservation_id).exists())
        refused("UPDATE hosting_runartifact SET filename='renamed' WHERE id=%s", (row.pk,))
        refused("UPDATE hosting_artifactreservation SET state='abandoned', closed_at=%s WHERE id=%s", (now, row.reservation_id))
        refused("UPDATE hosting_artifactreservation SET blocks='[]' WHERE id=%s", (row.reservation_id,))  # closed
        refused(
            "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)"
            " VALUES(%s,%s,'kept',%s,8,'open',%s,%s)",
            (self.repo_row.pk, self.job.pk, "e" * 32, now, now + timedelta(hours=1)),
        )  # the name is live in this attempt
        self.stop_job()
        refused(
            "INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)"
            " VALUES(%s,%s,'late',%s,8,'open',%s,%s)",
            (self.repo_row.pk, self.job.pk, "c" * 32, now, now + timedelta(hours=1)),
        )
