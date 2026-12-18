"""Private storage for Actions dependency caches.

An entry's archive arrives in one upload, streamed to a private temporary file outside any write
transaction and moved into place by a short one. Finalizing hashes the file outside the
transaction, then seals it in one that rechecks the entry and that the path still names the file
it hashed. SQLite's IMMEDIATE transactions serialize installs, finalizes, evictions and
abandonment, so a closed entry's file is never replaced or sealed again.

Files live under `$GIT_PLATFORM_DATA/caches/<repository>/`: `entries/<token>` holds an entry's
archive and `incoming/<token>-<random>` an upload in progress. Caches are disposable; losing a
file costs a cache miss.
"""

import hashlib
import os
import re
import secrets
import stat
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Substr
from django.utils import timezone

from .. import layout
from ..artifact_store import _open_private, _Scan, _smallest
from ..errors import GIT_LIMIT, Problem, Unavailable, invalid
from ..models import ActionJob, CacheEntry

# One upload is one request, so the HTTP request limit bounds an entry (see Problems in the plan).
ENTRY_LIMIT = GIT_LIMIT
MAX_ENTRIES = 512
UPLOAD_TTL = timedelta(hours=6)
# A lookup leases its entry for as long as the download URL it hands out stays valid.
LEASE = timedelta(minutes=10)
IDLE = timedelta(days=7)
MAX_KEYS = 10
KEY_LIMIT = 512
CHUNK = 1024**2
PURGE_BATCH = 64
# Files one orphan sweep may examine; a cursor carries the walk to the next pass.
SWEEP_ENTRIES = 1024
LIVE = ("open", "finalized")
_TOKEN = re.compile("[0-9a-f]{32}")
_VERSION = re.compile("[0-9a-f]{64}")
_REPO = re.compile("[1-9][0-9]{0,18}")
_AREAS = ("entries", "incoming")
_NAMES = {"entries": _TOKEN, "incoming": re.compile("[0-9a-f]{32}-[0-9a-f]{16}")}


class Refused(Exception):
    """A save the client should log and not retry, such as a taken key or a full budget."""


def entry_limit():
    """The largest entry the budgets allow; an open upload holds this much until it finishes."""
    return min(ENTRY_LIMIT, settings.ACTIONS_CACHE_BYTES, settings.ACTIONS_CACHE_TOTAL_BYTES)


def check_key(key):
    if not isinstance(key, str) or not 1 <= len(key) <= KEY_LIMIT or "," in key or "\x00" in key:
        raise invalid(f"Give each cache key as 1–{KEY_LIMIT} characters without commas.")
    return key


def check_version(version):
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise invalid("Give the cache version as 64 lower-case hex digits.")
    return version


def _private_dir(*parts, create=False):
    directory = settings.DATA
    for part in ("caches", *parts):
        directory /= part
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("Cache storage must be private")
    return directory


def _entry_path(entry, *, create=False):
    # The server-generated token, never the client's key, names an entry's file.
    if not _TOKEN.fullmatch(entry.token or ""):
        raise OSError("Invalid cache identity")
    return _private_dir(str(entry.repo_id), "entries", create=create) / entry.token


def _sync(entry):
    repo = _private_dir(str(entry.repo_id))
    for directory in (repo / "entries", repo, repo.parent, settings.DATA):
        try:
            layout.sync(directory)
        except FileNotFoundError:
            pass


def _unlink(target):
    try:
        target.unlink(missing_ok=True)
        layout.sync(target.parent)
    except FileNotFoundError:
        pass


def usage(entries):
    """Live entries and the bytes they hold: finalized entries at their size, open ones at the
    entry limit."""
    row = entries.filter(state__in=LIVE).aggregate(
        count=Count("pk"),
        stored=Sum("size", filter=Q(state="finalized"), default=0),
        open=Count("pk", filter=Q(state="open")),
    )
    return {
        "stored_count": row["count"] - row["open"],
        "stored_bytes": row["stored"],
        "reserved_count": row["open"],
        "reserved_bytes": row["open"] * entry_limit(),
    }


def _make_room(entries, budget, max_count, now):
    """Evict the least recently used finalized entries among `entries`, skipping leased ones, until
    one more open entry fits. Runs inside the caller's write transaction. Returns the evicted
    entries, whose files the caller removes after commit; raises Refused if they cannot make room."""
    totals = usage(entries)
    count = totals["stored_count"] + totals["reserved_count"]
    held = totals["stored_bytes"] + totals["reserved_bytes"]

    def fits():
        return held + entry_limit() <= budget and (max_count is None or count + 1 <= max_count)

    victims = []
    if not fits():
        for victim in entries.filter(state="finalized", used_at__lte=now - LEASE).order_by("used_at", "pk"):
            victims.append(victim)
            count, held = count - 1, held - victim.size
            if fits():
                break
        else:
            raise Refused("The cache budget is full and every entry is in use; the cache was not saved.")
        CacheEntry.objects.filter(pk__in=[v.pk for v in victims]).update(state="evicted", closed_at=now)
    return victims


def create(job, scope, key, version, *, now=None):
    """Open an entry for `key` and `version` in `scope` for a running job and return it.

    The first writer wins: a live entry with the same key and version in the scope refuses the
    save. Evicts least recently used entries when the repository or global budget requires it.
    Raises Refused for a taken key or a budget it cannot meet, 400 for an invalid key or version,
    409 `cache_job_not_running` once the job has stopped. Creates no file.
    """
    check_key(key)
    check_version(version)
    now = now or timezone.now()
    with transaction.atomic():
        job = ActionJob.objects.filter(pk=job.pk).first()
        if job is None or job.status != "running":
            raise Problem(409, "cache_job_not_running", "Caches can only be saved while the job runs.")
        if CacheEntry.objects.filter(
            repo_id=job.repo_id, scope=scope, key=key, version=version, state__in=LIVE
        ).exists():
            raise Refused("Another job already saved or is saving this key and version; the cache was not saved.")
        evicted = _make_room(
            CacheEntry.objects.filter(repo_id=job.repo_id), settings.ACTIONS_CACHE_BYTES, MAX_ENTRIES, now
        )
        evicted += _make_room(CacheEntry.objects.all(), settings.ACTIONS_CACHE_TOTAL_BYTES, None, now)
        entry = CacheEntry.objects.create(
            repo_id=job.repo_id,
            job=job,
            scope=scope,
            key=key,
            version=version,
            token=secrets.token_hex(16),
            created_at=now,
            expires_at=now + UPLOAD_TTL,
        )
    for victim in evicted:
        _remove_files(victim)
    return entry


def _live(entry, now=None):
    """The entry, freshly read, if it is open, before its deadline and its job still runs."""
    now = now or timezone.now()
    fresh = (
        CacheEntry.objects.select_related("job").filter(pk=entry.pk, state="open", expires_at__gt=now).first()
    )
    if fresh is None or fresh.job.status != "running":
        raise Problem(409, "cache_upload_closed", "This cache upload is no longer open.")
    return fresh


def upload(entry, stream, length):
    """Store `length` bytes read from `stream` as the open entry's archive, replacing an earlier
    upload.

    The bytes go to a private temporary file outside any write transaction, so a slow client holds
    no lock. A short transaction then rechecks the entry and renames the file into place. Raises
    413 above the entry limit, 400 when the body ends early, 409 `cache_upload_closed` when the
    entry is no longer open, 503 on storage failure.
    """
    if length > entry_limit():
        raise Problem(413, "RequestBodyTooLarge", f"A cache entry holds at most {entry_limit()} bytes.")
    _live(entry)
    temporary = None
    try:
        directory = _private_dir(str(entry.repo_id), "incoming", create=True)
        temporary = directory / f"{entry.token}-{secrets.token_hex(8)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            left = length
            while left:
                chunk = stream.read(min(CHUNK, left))
                if not chunk:
                    raise invalid("The upload ended before its Content-Length.")
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view):]
                left -= len(chunk)
            os.fsync(fd)
        finally:
            os.close(fd)
        with transaction.atomic():
            _live(entry)
            os.replace(temporary, _entry_path(entry, create=True))
            temporary = None
            _sync(entry)
    except OSError:
        raise Unavailable("Cache storage") from None
    finally:
        if temporary is not None:
            _unlink(temporary)


def _digest(fd, size):
    """The SHA-256 of the first `size` bytes, or None if the file is shorter."""
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        chunk = os.pread(fd, min(CHUNK, size - offset), offset)
        if not chunk:
            return None
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()


def finalize(entry, size):
    """Seal the open entry's uploaded archive once its size matches and return the entry.

    The file is hashed outside the write transaction. The transaction rechecks that the entry is
    open and that the path still names the hashed file, then seals it read-only and commits the
    size and digest. Raises 400 when nothing or a different size was uploaded, 409
    `cache_upload_closed` or `cache_upload_replaced` (a later upload replaced the file; finalize
    again), 503 on storage failure.
    """
    if type(size) is not int or not 1 <= size <= entry_limit():
        raise invalid(f"Give the size as 1–{entry_limit()} bytes.")
    _live(entry)
    try:
        target = _entry_path(entry)
        fd, info = _open_private(target, os.O_RDONLY)
    except FileNotFoundError:
        raise invalid("Nothing was uploaded.") from None
    except OSError:
        raise Unavailable("Cache storage") from None
    try:
        if info.st_size != size:
            raise invalid(f"The upload has {info.st_size} bytes, not {size}.")
        digest = _digest(fd, size)
        with transaction.atomic():
            fresh = _live(entry)
            current = os.lstat(target)
            if digest is None or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise Problem(409, "cache_upload_replaced", "A later upload replaced the archive; finalize again.")
            os.fchmod(fd, 0o400)
            os.fsync(fd)
            _sync(fresh)
            now = timezone.now()
            CacheEntry.objects.filter(pk=fresh.pk).update(
                state="finalized", size=size, sha256=digest, finalized_at=now, used_at=now
            )
    except OSError:
        raise Unavailable("Cache storage") from None
    finally:
        os.close(fd)
    return CacheEntry.objects.get(pk=entry.pk)


def lookup(repo_id, scopes, key, restore_keys, version, *, now=None):
    """The entry to restore, leased for LEASE so eviction skips it, or None.

    Searches the scopes in order and stops at the first with a match. Within a scope it tries the
    exact key, then the key as a prefix, then each restore key as a prefix; the newest finalized
    entry of the version wins. Comparisons are case-sensitive. Entries idle past IDLE never match.
    """
    now = now or timezone.now()
    for scope in scopes:
        live = CacheEntry.objects.filter(
            repo_id=repo_id, scope=scope, version=version, state="finalized", used_at__gt=now - IDLE
        ).order_by("-finalized_at", "-pk")
        found = live.filter(key=key).first()
        for prefix in (key, *restore_keys):
            if found is not None:
                break
            found = live.annotate(head=Substr("key", 1, len(prefix))).filter(head=prefix).first()
        if found is None:
            continue
        with transaction.atomic():
            CacheEntry.objects.filter(pk=found.pk, state="finalized", used_at__lt=now).update(used_at=now)
            if CacheEntry.objects.filter(pk=found.pk, state="finalized").exists():
                return found
        return None
    return None


def open_archive(entry):
    """Open a finalized entry's archive after checking its digest; returns the descriptor, which
    the caller closes.

    A missing or damaged archive evicts the entry and raises 404 `BlobNotFound`. Eviction unlinks
    the path, but an open descriptor keeps reading the same bytes, so a download in progress
    completes. Raises 503 on storage failure.
    """
    try:
        fd, info = _open_private(_entry_path(entry), os.O_RDONLY)
    except FileNotFoundError:
        fd = None
    except OSError:
        raise Unavailable("Cache storage") from None
    if fd is not None:
        try:
            if (
                info.st_mode & 0o777 == 0o400
                and info.st_size == entry.size
                and _digest(fd, entry.size) == entry.sha256
            ):
                return fd
        except OSError:
            os.close(fd)
            raise Unavailable("Cache storage") from None
        os.close(fd)
    evict(entry)
    raise Problem(404, "BlobNotFound", "The cache entry was missing or damaged and has been removed.")


def _remove_files(entry):
    """Delete a closed entry's archive. Once an entry leaves `open`, no upload installs a file for
    it, and an upload still writing its temporary file deletes it when the install fails."""
    try:
        _unlink(_entry_path(entry))
    except OSError:
        pass


def _close(entry, from_state, to_state, now, *, defer_cleanup=False, **still):
    with transaction.atomic():
        closed = (
            CacheEntry.objects.filter(pk=entry.pk, state=from_state, **still).update(state=to_state, closed_at=now)
        )
    if closed:
        if defer_cleanup:
            transaction.on_commit(lambda: _remove_files(entry))
        else:
            _remove_files(entry)
    return bool(closed)


def evict_unleased(entry, now):
    """Evict inside the administrator's write transaction, preserving the file on rollback."""
    return _close(
        entry, "finalized", "evicted", now, defer_cleanup=True, used_at__lte=now - LEASE
    )


def evict(entry, *, now=None, idle_before=None):
    """Close a finalized entry and delete its archive. Returns False if it was not finalized, or,
    given `idle_before`, if it was used after that time: a lookup may renew an entry between the
    caller's selection and this update, and its lease must survive."""
    still = {} if idle_before is None else {"used_at__lte": idle_before}
    return _close(entry, "finalized", "evicted", now or timezone.now(), **still)


def abandon(entry, *, now=None):
    """Close an open entry and delete its archive. Returns False if it was no longer open."""
    return _close(entry, "open", "abandoned", now or timezone.now())


def reconcile(*, repo=None, limit=PURGE_BATCH, deadline=None):
    """Abandon open entries whose job stopped or whose deadline passed, evict entries idle past
    IDLE, delete closed rows, then sweep files no live entry owns. Returns the operations
    performed, at most `limit`.
    """

    def budget():
        return done < limit and (deadline is None or time.monotonic() < deadline)

    done = 0
    now = timezone.now()
    entries = CacheEntry.objects.all() if repo is None else CacheEntry.objects.filter(repo=repo)
    stale = entries.filter(state="open").filter(Q(expires_at__lte=now) | ~Q(job__status="running"))
    idle = entries.filter(state="finalized", used_at__lte=now - IDLE)

    def evict_idle(entry, *, now):
        return evict(entry, now=now, idle_before=now - IDLE)

    for queryset, close in ((stale.order_by("expires_at"), abandon), (idle.order_by("used_at"), evict_idle)):
        for entry in queryset[:limit]:
            if not budget():
                return done
            if close(entry, now=now):
                done += 1
    if budget():
        closed = list(entries.filter(state__in=("abandoned", "evicted")).values_list("pk", flat=True)[: limit - done])
        if closed:
            with transaction.atomic():
                deleted, _ = CacheEntry.objects.filter(pk__in=closed, state__in=("abandoned", "evicted")).delete()
            done += deleted
    if budget():
        done += _sweep(repo, limit - done, budget)
    return done


def _directories(repo, scan, start):
    """(repository, area index, name after) from `start` onwards, wrapping once to the beginning.
    Repository directories are listed through `scan` in batches, never all at once."""
    for lap_start in (start, (0, 0, "")):
        repo_after = lap_start[0] - 1
        while not scan.stopped:
            if repo is not None:
                ids = [repo.pk] if repo.pk > repo_after else []
            else:
                ids = [int(name) for name in _smallest(scan, _private_dir(), _REPO, int, repo_after, 64)]
            if not ids:
                break
            for repo_id in ids:
                for index in range(len(_AREAS)):
                    if (repo_id, index) >= lap_start[:2]:
                        yield repo_id, index, lap_start[2] if (repo_id, index) == lap_start[:2] else ""
            repo_after = ids[-1]
            if repo is not None:
                break


def _cursor_path(repo):
    return (_private_dir() if repo is None else _private_dir(str(repo.pk))) / "sweep-cursor"


def _read_cursor(repo):
    try:
        repo_id, area, name = _cursor_path(repo).read_text().split("\n")[:3]
        if area not in _AREAS or not (name == "" or _NAMES[area].fullmatch(name)):
            return None
        return (int(repo_id), _AREAS.index(area), name)
    except (OSError, ValueError):
        return None


def _sweep(repo, limit, budget):
    """Delete files that no live entry owns: archives of closed or deleted entries and temporary
    files of entries no longer open.

    Shares the artifact sweep's bounds (`artifact_store._sweep`): one pass examines at most
    SWEEP_ENTRIES files and reads a bounded number of directory entries, and a cursor file carries
    the walk to the next pass in (repository, area, name) order. A file appears only after its
    entry's row commits, so a name without a live row is garbage.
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
            names = _smallest(scan, directory, _NAMES[area], str, after, left)
            states = dict(
                CacheEntry.objects.filter(token__in={name[:32] for name in names}, state__in=LIVE).values_list(
                    "token", "state"
                )
            )
            for name in names:
                if removed >= limit or not budget():
                    break
                left -= 1
                examined = (repo_id, area, name)
                state = states.get(name[:32])
                if state == "open" or (state == "finalized" and area == "entries"):
                    continue
                try:
                    _unlink(directory / name)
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
