"""Private, immutable run outputs from native runs and Actions jobs.

Native outputs are written in one step under the execution lock. Actions uploads reserve quota,
append to a private staging file, and are verified and installed before their row commits. Each
append and finalize does its state check and file work inside one SQLite write transaction, which
serializes them with each other and with abandonment.
"""

import hashlib
import heapq
import os
import re
import secrets
import stat
import struct
import time
import zipfile
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from . import files, layout
from .errors import Problem, Unavailable, invalid
from .models import ActionJob, ArtifactReservation, RunArtifact, Space

RUN_LIMIT = 16 * 1024**2
FILE_LIMIT = 8 * 1024**2
MAX_FILES = 4096
PURGE_BATCH = 64
RESERVATION_TTL = timedelta(hours=6)
# An archive is inspected, never unpacked: its central directory must stay within these bounds.
ARCHIVE_ENTRIES = 4096
ARCHIVE_BYTES = 256 * 1024**2
# Directory entries one orphan sweep may examine; a cursor carries the walk to the next pass.
SWEEP_ENTRIES = 1024
# Directory entries one sweep may read, so listing stays bounded however large a directory grows.
SWEEP_SCAN = 16 * SWEEP_ENTRIES
# Blocks one upload may stage; upload-artifact sends one 8 MiB block per buffer.
MAX_BLOCKS = 64
_BLOCK_ID = re.compile("[A-Za-z0-9+/=_-]{1,128}")
_TOKEN = re.compile("[0-9a-f]{32}")
ZIP_TYPE = "application/zip"
# download-artifact v8 (@actions/artifact 6.3.1) extracts every one of these as a zip archive.
ZIP_TYPES = frozenset((ZIP_TYPE, "application/x-zip-compressed", "application/zip-compressed"))
# RFC 6838 type and subtype names, lower-cased, with no parameters.
_CONTENT_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,62}/[a-z0-9][a-z0-9!#$&^_.+-]{0,62}")
_FORBIDDEN_NAME = re.compile(r'["*/:<>?\\|\x00-\x1f\x7f]')


def _conflict(code, detail):
    return Problem(409, code, detail)


def validate(spec):
    if (
        not isinstance(spec, dict)
        or spec.keys() not in ({"filename"}, {"filename", "space", "version"})
        or not isinstance(spec["filename"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", spec["filename"])
        or spec["filename"].endswith(".")
    ):
        raise invalid(
            "Give the artifact a single filename using letters, digits, dots, hyphens or underscores."
        )
    if "space" in spec and (
        not isinstance(spec["space"], str)
        or not re.fullmatch("[0-9a-f]{32}", spec["space"])
        or type(spec["version"]) is not int
        or not 0 < spec["version"] < 2**53
    ):
        raise invalid("Select an active private space and its current audience version.")


def current(repo, spec):
    return (
        "space" not in spec
        or Space.objects.filter(
            repo=repo,
            repo__mode_record__mode="hybrid",
            pk=spec["space"],
            version=spec["version"],
            sealed=False,
        ).exists()
    )


def _private_dir(*parts, create=False):
    directory = settings.DATA
    for part in ("artifacts", *parts):
        directory /= part
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("Artifact storage must be private")
    return directory


def path(run, step, *, create=False):
    # Use the verified run identity, never an output filename, for host paths.
    if not re.fullmatch("[a-f0-9]{32}", run.claim or "") or not re.fullmatch(
        "[a-z0-9_-]{1,32}", step
    ):
        raise OSError("Invalid artifact identity")
    return _private_dir(str(run.repo_id), create=create) / f"{run.claim}-{step}"


def _token_path(reservation, area, *, create=False):
    # The server-generated token, never the artifact name, names an upload's files.
    if not _TOKEN.fullmatch(reservation.token or "") or area not in ("staging", "actions"):
        raise OSError("Invalid artifact identity")
    return _private_dir(str(reservation.repo_id), area, create=create) / reservation.token


def staged_path(reservation, *, create=False):
    return _token_path(reservation, "staging", create=create)


def installed_path(reservation, *, create=False):
    return _token_path(reservation, "actions", create=create)


def _stored(repo):
    return RunArtifact.objects.filter(Q(run__repo=repo) | Q(reservation__repo=repo))


def _usage(repo):
    """Files and bytes the repository holds: stored artifacts plus open reservations at their
    reserved size. Callers hold the write transaction, so the check and the insert are atomic."""
    stored = _stored(repo).filter(purged=False).aggregate(count=Count("pk"), total=Sum("size", default=0))
    held = ArtifactReservation.objects.filter(repo=repo, state="open").aggregate(
        count=Count("pk"), total=Sum("max_size", default=0)
    )
    return stored["count"] + held["count"], stored["total"] + held["total"]


def publish(run, outputs):
    """Called inside final run authorization. A crash leaves a recoverable execution claim."""
    declarations = {s["name"]: s["artifact"] for s in run.workflow.expanded if "artifact" in s}
    if outputs.keys() != declarations.keys():
        return "artifact_invalid"
    if not outputs:
        return None
    if not all(current(run.repo, spec) for spec in declarations.values()):
        return "artifact_audience"
    now = timezone.now()
    count, total = _usage(run.repo)
    size = sum(map(len, outputs.values()))
    if (
        size > RUN_LIMIT
        or count + len(outputs) > MAX_FILES
        or (total + size > settings.ARTIFACT_BYTES)
    ):
        return "artifact_quota"
    for step, body in outputs.items():
        spec = declarations[step]
        target = path(run, step, create=True)
        with os.fdopen(
            os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        RunArtifact.objects.create(
            run=run,
            step=step,
            filename=spec["filename"],
            space_id=spec.get("space"),
            size=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            expires_at=now + timedelta(days=settings.ARTIFACT_DAYS),
        )
    # SQLite may commit the references only after the directory entries are durable.
    layout.sync(target.parent)
    layout.sync(target.parent.parent)
    layout.sync(settings.DATA)
    return None


def discard(run, step):
    try:
        target = path(run, step)
        target.unlink(missing_ok=True)
        layout.sync(target.parent)
    except FileNotFoundError:
        pass


def interrupted(run):
    for step in run.workflow.expanded:
        if "artifact" in step:
            discard(run, step["name"])


def purge(repo):
    expired = (
        _stored(repo)
        .filter(purged=False, expires_at__lte=timezone.now())
        .select_related("run", "reservation")
        .order_by("expires_at")
    )
    rows = list(expired[: PURGE_BATCH + 1])
    for row in rows[:PURGE_BATCH]:
        if row.run_id is not None:
            discard(row.run, row.step)
        else:
            _unlink(installed_path(row.reservation))
        row.purged = True
        row.save(update_fields=["purged"])
    return len(rows) > PURGE_BATCH


def _row_path(row):
    return path(row.run, row.step) if row.run_id is not None else installed_path(row.reservation)


def content(row):
    """The stored bytes of `row`, checked against its recorded size. Raises 503 when the file is
    missing, replaced or a different length."""
    try:
        fd = os.open(_row_path(row), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != row.size or info.st_nlink != 1:
                raise OSError
            data = stream.read(row.size + 1)
    except OSError:
        raise Unavailable("Artifact storage") from None
    if len(data) != row.size:
        raise Unavailable("Artifact storage")
    return data


def available(row):
    """Whether the stored file of a live `row` is still in place at its recorded size, from its
    metadata alone; `content` still checks the bytes when they are read."""
    try:
        info = os.lstat(_row_path(row))
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == row.size and info.st_nlink == 1


def read(row):
    return files.attachment(row, content(row))


# Actions uploads.


def _check_name(name):
    if (
        not isinstance(name, str)
        or not 0 < len(name) <= 120
        or name != name.strip()
        or _FORBIDDEN_NAME.search(name)
        or any(0xD800 <= ord(c) <= 0xDFFF for c in name)
    ):
        raise invalid('Name the artifact with 1 to 120 characters, without " : < > | * ? / \\ or control characters.')


def _check_size(value, low=1):
    if type(value) is not int or not low <= value <= FILE_LIMIT:
        raise invalid(f"Give a size between {low} and {FILE_LIMIT} bytes.")


def reserve(job, name, max_size, *, content_type=ZIP_TYPE, now=None, ttl=RESERVATION_TTL):
    """Hold `max_size` bytes and one file of the repository quota for an upload by a running job.

    A name is unique among the attempt's open uploads and live artifacts, across its jobs; a
    deleted or purged artifact frees its name. Raises 400 for an invalid name or size, 409 `artifact_job_not_running`, `artifact_name_taken`
    or `artifact_quota`. Creates no file: the first append does, after this row has committed.
    """
    _check_name(name)
    _check_size(max_size)
    if not isinstance(content_type, str) or not _CONTENT_TYPE.fullmatch(content_type):
        raise invalid("Give the artifact's media type as a lower-case type/subtype.")
    now = now or timezone.now()
    with transaction.atomic():
        job = ActionJob.objects.select_related("attempt").filter(pk=job.pk).first()
        if job is None or job.status != "running":
            raise _conflict("artifact_job_not_running", "Artifacts can only be uploaded while the job runs.")
        live = Q(state="open") | Q(state="finalized", artifact__purged=False)
        if ArtifactReservation.objects.filter(live, job__attempt_id=job.attempt_id, name=name).exists():
            raise _conflict("artifact_name_taken", "This run attempt already has an artifact with this name.")
        count, total = _usage(job.repo_id)
        attempt = ArtifactReservation.objects.filter(job__attempt_id=job.attempt_id)
        attempt_bytes = (
            attempt.filter(state="open").aggregate(total=Sum("max_size", default=0))["total"]
            + RunArtifact.objects.filter(reservation__job__attempt_id=job.attempt_id, purged=False).aggregate(
                total=Sum("size", default=0)
            )["total"]
        )
        if (
            count + 1 > MAX_FILES
            or total + max_size > settings.ARTIFACT_BYTES
            or attempt_bytes + max_size > RUN_LIMIT
        ):
            raise _conflict("artifact_quota", "The artifact would exceed the storage quota.")
        return ArtifactReservation.objects.create(
            repo_id=job.repo_id,
            job=job,
            name=name,
            token=secrets.token_hex(16),
            max_size=max_size,
            content_type=content_type,
            created_at=now,
            expires_at=now + ttl,
        )


def _live(reservation, now=None):
    """The reservation, freshly read, if it is open, unexpired and its job still runs.

    Called inside the caller's write transaction: SQLite's IMMEDIATE mode makes that transaction
    the only writer, so a check here and the file work after it cannot interleave with another
    append, finalize, abandon or reconcile of the same upload.
    """
    now = now or timezone.now()
    fresh = (
        ArtifactReservation.objects.select_related("job")
        .filter(pk=reservation.pk, state="open", expires_at__gt=now)
        .first()
    )
    if fresh is None or fresh.job.status != "running":
        raise _conflict("artifact_upload_closed", "This upload is no longer open.")
    return fresh


def _open_private(target, flags):
    """Open `target` without following links and check that it is a private regular file with one
    link that the path still names."""
    fd = os.open(target, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        current = os.lstat(target)
        if (
            (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
        ):
            raise OSError("Artifact storage must be private")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def _write(reservation, offset, data, *, truncate=False):
    """Write `data` at `offset` of the staging file inside the caller's write transaction.

    Only offset 0 creates the file. Without `truncate` the staged size must equal `offset`; with
    it, bytes past `offset` are discarded first (a retried block). Returns the new size.
    """
    try:
        target = staged_path(reservation, create=offset == 0)
        fd, info = _open_private(target, os.O_WRONLY | (os.O_CREAT if offset == 0 else 0))
    except FileNotFoundError:
        raise _conflict("artifact_offset", "The upload has 0 bytes.") from None
    except OSError:
        raise Unavailable("Artifact storage") from None
    try:
        if info.st_mode & 0o777 != 0o600:
            raise Unavailable("Artifact storage")
        if info.st_size < offset or (info.st_size != offset and not truncate):
            raise _conflict("artifact_offset", f"The upload has {info.st_size} bytes.")
        if info.st_size > offset:
            os.ftruncate(fd, offset)
        view = memoryview(data)
        while view:
            written = os.pwrite(fd, view, offset)
            offset += written
            view = view[written:]
        os.fsync(fd)
        return offset
    except OSError:
        raise Unavailable("Artifact storage") from None
    finally:
        os.close(fd)


def append(reservation, offset, data):
    """Write `data` at `offset`, which must equal the bytes staged so far. Returns the new size.

    The state check and the write share one write transaction (see `_live`), so an abandoned or
    finalized upload never gains bytes. Raises 400 for bad arguments or a write past `max_size`,
    409 `artifact_upload_closed` once the upload is no longer open, and 409 `artifact_offset`
    (detail names the staged size) when `offset` is not the staged size; only an append at offset
    0 creates the staging file.
    """
    if type(offset) is not int or offset < 0 or not isinstance(data, bytes) or not data:
        raise invalid("Give a non-negative offset and at least one byte.")
    with transaction.atomic():
        fresh = _live(reservation)
        if offset + len(data) > fresh.max_size:
            raise invalid("The upload exceeds its reserved size.")
        return _write(fresh, offset, data)


def stage_block(reservation, block_id, data):
    """Stage one block of an upload (Azure Put Block), or the whole body when `block_id` is None
    (Put Blob). Returns the staged size.

    Blocks are appended in arrival order and recorded as `[block_id, size]`. Repeating the last
    block ID replaces that block, so a retried request is harmless; repeating an earlier one is
    refused. Put Blob replaces the body and is refused once blocks are staged. Raises 400 for a
    bad ID, an empty body, too many blocks or a body past `max_size`, 409 `artifact_upload_closed`
    or `artifact_blocks`.
    """
    if block_id is not None and (not isinstance(block_id, str) or not _BLOCK_ID.fullmatch(block_id)):
        raise invalid("Give a base64 block ID of at most 128 characters.")
    if not isinstance(data, bytes) or not data:
        raise invalid("Send at least one byte.")
    with transaction.atomic():
        fresh = _live(reservation)
        blocks = [list(block) for block in fresh.blocks]
        if block_id is None:
            if blocks:
                raise _conflict("artifact_blocks", "Blocks are already staged for this upload.")
        elif blocks and blocks[-1][0] == block_id:
            blocks.pop()
        elif any(staged == block_id for staged, _size in blocks):
            raise _conflict("artifact_blocks", "Only the last block may be sent again.")
        if len(blocks) >= MAX_BLOCKS:
            raise invalid(f"An upload may have at most {MAX_BLOCKS} blocks.")
        offset = sum(size for _id, size in blocks)
        if offset + len(data) > fresh.max_size:
            raise invalid("The upload exceeds its reserved size.")
        size = _write(fresh, offset, data, truncate=True)
        if block_id is not None:
            blocks.append([block_id, len(data)])
            ArtifactReservation.objects.filter(pk=fresh.pk).update(blocks=blocks)
        return size


def commit_blocks(reservation, block_ids):
    """Accept an Azure Put Block List that names exactly the staged blocks in order. Returns the
    staged size. Raises 400 when the list differs, 409 `artifact_upload_closed`."""
    with transaction.atomic():
        fresh = _live(reservation)
        if not fresh.blocks or [block_id for block_id, _size in fresh.blocks] != block_ids:
            raise invalid("The block list must name the staged blocks in the order they were sent.")
        return sum(size for _id, size in fresh.blocks)


def delete(job, name):
    """Delete the job's own live artifact `name`, freeing the name. Returns the purged row.

    Raises 404 `artifact_not_found`. The file is removed after the row commits; a failed unlink
    leaves an unowned file for the sweep.
    """
    with transaction.atomic():
        row = (
            RunArtifact.objects.select_related("reservation")
            .filter(reservation__job_id=job.pk, reservation__name=name, purged=False)
            .first()
        )
        if row is None or not RunArtifact.objects.filter(pk=row.pk, purged=False).update(purged=True):
            raise Problem(404, "artifact_not_found", "This job has no artifact with this name.")
    try:
        _unlink(installed_path(row.reservation))
    except OSError:
        pass
    row.purged = True
    return row


def inspect_archive(stream, size):
    """Check a zip archive's central directory without decompressing anything.

    Refuses unreadable archives, encrypted entries, methods other than stored and deflate,
    absolute or parent-relative names, backslashes, NUL, drive letters, symbolic links, duplicate
    names, overlapping entries, more than ARCHIVE_ENTRIES entries and more than ARCHIVE_BYTES of
    declared uncompressed content.
    """
    try:
        with zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OverflowError, NotImplementedError,
            UnicodeDecodeError, KeyError, IndexError, struct.error):
        raise invalid("The artifact is not a readable zip archive.") from None
    if len(entries) > ARCHIVE_ENTRIES:
        raise invalid(f"The archive has more than {ARCHIVE_ENTRIES} entries.")
    seen, total = set(), 0
    for entry in entries:
        name = entry.orig_filename
        parts = name.rstrip("/").split("/")
        if (
            not name
            or name.startswith("/")
            or "\\" in name
            or "\x00" in name
            or re.match("[A-Za-z]:", name)
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise invalid("The archive contains an unsafe entry name.")
        if stat.S_ISLNK(entry.external_attr >> 16):
            raise invalid("The archive contains a symbolic link.")
        if entry.flag_bits & 0x1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise invalid("The archive uses encryption or an unsupported compression method.")
        if name.rstrip("/") in seen:
            raise invalid("The archive contains duplicate names.")
        seen.add(name.rstrip("/"))
        total += entry.file_size
        if total > ARCHIVE_BYTES:
            raise invalid(f"The archive expands past {ARCHIVE_BYTES} bytes.")
    # A local header takes at least 30 bytes before its data; entries may not share bytes.
    end = 0
    for entry in sorted(entries, key=lambda e: e.header_offset):
        if entry.header_offset < end or entry.header_offset + 30 + entry.compress_size > size:
            raise invalid("The archive has overlapping or truncated entries.")
        end = entry.header_offset + 30 + entry.compress_size


def _verify(fd, info, size, sha256, archive):
    if info.st_size != size:
        raise invalid(f"The upload has {info.st_size} bytes, not {size}.")
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        chunk = os.pread(fd, min(1024**2, size - offset), offset)
        if not chunk:
            raise Unavailable("Artifact storage")
        digest.update(chunk)
        offset += len(chunk)
    if digest.hexdigest() != sha256:
        raise invalid("The upload does not match its SHA-256 digest.")
    if archive:
        with open(fd, "rb", closefd=False) as stream:
            inspect_archive(stream, size)


def _sync_upload_dirs(reservation):
    repo = _private_dir(str(reservation.repo_id))
    for directory in (repo / "staging", repo / "actions", repo, repo.parent, settings.DATA):
        try:
            layout.sync(directory)
        except FileNotFoundError:
            pass


def finalize(reservation, *, size, sha256, archive):
    """Verify the staged upload, install it read-only and commit its artifact row.

    One write transaction covers the state check, verification, installation and the row (see
    `_live`), so a concurrent finalize, append or abandon waits and then finds the upload closed.
    The length and SHA-256 are checked against the staged bytes, and an archive's central
    directory against the archive bounds. The verified file is renamed into place and the
    directories synced before the row commits. If the commit fails after the rename, a retry
    verifies the installed file instead. Returns the RunArtifact row.

    Raises 400 when the upload does not match or is unsafe, 409 `artifact_upload_closed` when the
    reservation is no longer open, 503 on storage failure. A refusal leaves every file in place;
    the reconciler removes files of closed uploads.
    """
    _check_size(size)
    if not isinstance(sha256, str) or not re.fullmatch("[0-9a-f]{64}", sha256) or type(archive) is not bool:
        raise invalid("Give the upload's size, lower-case SHA-256 digest and whether it is an archive.")
    with transaction.atomic():
        fresh = _live(reservation)
        for area in ("staging", "actions"):
            try:
                source = _token_path(fresh, area)
                fd, info = _open_private(source, os.O_RDONLY)
                break
            except FileNotFoundError:
                continue
            except OSError:
                raise Unavailable("Artifact storage") from None
        else:
            raise invalid("Nothing was uploaded.")
        try:
            if area == "actions" and info.st_mode & 0o777 != 0o400:
                raise Unavailable("Artifact storage")
            _verify(fd, info, size, sha256, archive)
            if area == "staging":
                os.fchmod(fd, 0o400)
                os.fsync(fd)
                os.rename(source, installed_path(fresh, create=True))
            _sync_upload_dirs(fresh)
        except OSError:
            raise Unavailable("Artifact storage") from None
        finally:
            os.close(fd)
        now = timezone.now()
        row = RunArtifact.objects.create(
            reservation=fresh,
            step="",
            filename=fresh.name,
            size=size,
            sha256=sha256,
            expires_at=now + timedelta(days=settings.ARTIFACT_DAYS),
        )
        ArtifactReservation.objects.filter(pk=fresh.pk).update(state="finalized", closed_at=now)
        return row


def _unlink(target):
    try:
        target.unlink(missing_ok=True)
        layout.sync(target.parent)
    except FileNotFoundError:
        pass


def abandon(reservation, *, now=None):
    """Close an open reservation and delete its files. Returns False if it was no longer open."""
    now = now or timezone.now()
    with transaction.atomic():
        closed = ArtifactReservation.objects.filter(pk=reservation.pk, state="open").update(
            state="abandoned", closed_at=now
        )
    if closed:
        _remove_files(reservation)
    return bool(closed)


def _remove_files(reservation):
    """Delete a closed upload's files. Once a reservation leaves `open`, no append or finalize
    touches its files again, so no lock is needed."""
    for area in ("staging", "actions"):
        try:
            _unlink(_token_path(reservation, area))
        except FileNotFoundError:
            pass


def reconcile(*, repo=None, limit=PURGE_BATCH, deadline=None):
    """Abandon open reservations that expired or whose job stopped running, then sweep files no
    live upload or artifact owns. Returns the operations performed, at most `limit`.

    An upload's files appear only after its reservation commits, so a file whose token has no
    reservation is an orphan. An installed file of an open reservation may be a finalize in
    progress and is kept.
    """
    def budget():
        return done < limit and (deadline is None or time.monotonic() < deadline)

    done = 0
    now = timezone.now()
    stale = ArtifactReservation.objects.filter(state="open").filter(
        Q(expires_at__lte=now) | ~Q(job__status="running")
    )
    if repo is not None:
        stale = stale.filter(repo=repo)
    for reservation in stale.order_by("expires_at")[:limit]:
        if not budget():
            return done
        try:
            if abandon(reservation, now=now):
                done += 1
        except OSError:
            continue
    if budget():
        done += _sweep(repo, limit - done, budget)
    return done


_AREAS = ("actions", "staging")
_REPO = re.compile("[1-9][0-9]{0,18}")


class _Scan:
    """Directory entries one sweep may still read, and whether reading stopped early."""

    def __init__(self, budget):
        self.left = SWEEP_SCAN
        self.budget = budget
        self.stopped = False

    def names(self, directory, pattern):
        with os.scandir(directory) as listing:
            for entry in listing:
                if self.left <= 0 or (self.left % 64 == 0 and not self.budget()):
                    self.stopped = True
                    return
                self.left -= 1
                if pattern.fullmatch(entry.name):
                    yield entry.name


def _smallest(scan, directory, pattern, key, after, count):
    """At most `count` names in `directory` sorted by `key`, all after `after`, reading through
    `scan` so memory stays within `count` and reading within the pass's entry budget. When the
    budget stops the read early, the names are the smallest of the part read."""
    try:
        return heapq.nsmallest(
            count, (n for n in scan.names(directory, pattern) if key(n) > after), key=key
        )
    except OSError:
        return []


def _directories(repo, scan, start):
    """(repository, area index, token after) from `start` onwards, wrapping once to the beginning.
    Repository directories are listed through `scan` in batches, never all at once."""
    for lap_start in (start, (0, 0, "")):
        repo_after = lap_start[0] - 1
        while not scan.stopped:
            if repo is not None:
                ids = [repo.pk] if repo.pk > repo_after else []
            else:
                ids = _smallest(scan, _private_dir(), _REPO, int, repo_after, 64)
                ids = [int(name) for name in ids]
            if not ids:
                break
            for repo_id in ids:
                for index in range(len(_AREAS)):
                    if (repo_id, index) >= lap_start[:2]:
                        after = lap_start[2] if (repo_id, index) == lap_start[:2] else ""
                        yield repo_id, index, after
            repo_after = ids[-1]
            if repo is not None:
                break


def _cursor_path(repo):
    # A repository-scoped sweep keeps its own cursor, so sweeping one repository after another
    # does not reset either walk.
    return (_private_dir() if repo is None else _private_dir(str(repo.pk))) / "sweep-cursor"


def _read_cursor(repo):
    try:
        repo_id, area, name = _cursor_path(repo).read_text().split("\n")[:3]
        if area not in _AREAS or not (name == "" or _TOKEN.fullmatch(name)):
            return None
        return (int(repo_id), _AREAS.index(area), name)
    except (OSError, ValueError):
        return None


def _sweep(repo, limit, budget):
    """Delete files that no open upload or live artifact owns.

    One pass examines at most SWEEP_ENTRIES files and reads at most SWEEP_SCAN directory entries,
    checking the deadline while it reads. A cursor file records the last file examined, so the
    next pass continues after it in (repository, area, token) order and wraps at the end. A
    directory larger than the read budget yields the smallest tokens of the part read; at most
    MAX_FILES of a repository's files are live, so that part always holds garbage to delete and
    the directory shrinks until it fits.
    """
    scan = _Scan(budget)
    start = _read_cursor(repo) or (0, 0, "")
    left, removed, examined = SWEEP_ENTRIES, 0, None
    try:
        for repo_id, index, after in _directories(repo, scan, start):
            if left <= 0 or removed >= limit or not budget():
                break
            area = _AREAS[index]
            try:
                directory = _private_dir(str(repo_id), area)
            except OSError:
                continue
            tokens = _smallest(scan, directory, _TOKEN, str, after, left)
            states = {
                token: "purged" if purged else state
                for token, state, purged in ArtifactReservation.objects.filter(token__in=tokens).values_list(
                    "token", "state", "artifact__purged"
                )
            }
            for token in tokens:
                if removed >= limit or not budget():
                    break
                left -= 1
                examined = (repo_id, area, token)
                state = states.get(token)
                if state == "open" or (state == "finalized" and area == "actions"):
                    continue
                try:
                    _unlink(directory / token)
                    removed += 1
                except OSError:
                    continue
            if scan.stopped:
                break
    except OSError:
        pass
    if examined is not None:
        try:
            cursor_file = _cursor_path(repo)
            temporary = cursor_file.with_name("sweep-cursor.tmp")
            temporary.write_text("\n".join(map(str, examined)) + "\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, cursor_file)
        except OSError:
            pass
    return removed
