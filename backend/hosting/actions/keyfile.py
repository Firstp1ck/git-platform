"""Reading and writing operator key files for Actions (secret keys, OIDC signing keys).

A key file is JSON `{"active": id, "keys": {id: value}}` outside the data directory, owned by
the service account without group or other permissions. It is read on each use, so an operator
can rotate keys without a restart, and refused whole when unsafe or malformed.
"""

import fcntl
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

KEY_FILE_BYTES = 64 * 1024
KEY_ID = re.compile(r"[a-z0-9-]{1,32}\Z")
# How long a rotation command waits for another one holding the key file's lock.
LOCK_SECONDS = 30.0
LOCK_POLL_SECONDS = 0.05


class WriteError(Exception):
    """A key file write failed. `visible` says whether the new file may already be in place."""

    def __init__(self, operation, *, visible):
        super().__init__(operation)
        self.operation = operation
        self.visible = visible


def unique_members(pairs):
    """A JSON object, refusing duplicate names so no reader can pick a different key."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate member name")
    return data


def checked_path(configured, label, problem):
    """The configured path, which must be absolute and outside the data directory."""
    path = Path(configured)
    if not path.is_absolute() or path.resolve().is_relative_to(settings.DATA):
        raise problem(f"The {label} must be an absolute path outside the data directory.")
    return path


def read(configured, label, problem, *, max_keys, value_form="strings"):
    """Return (active, {id: value}) from the key file; `problem(detail)` builds each refusal.

    Values are returned as found; the caller checks their form, which `value_form` names in the
    refusal for a non-string value.
    """
    path = checked_path(configured, label, problem)
    try:
        # Non-blocking, so a FIFO or device at the path fails the regular-file check below
        # instead of holding the caller's transaction open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise problem(f"The {label} cannot be opened.") from None
    try:
        # Checked on the descriptor before fdopen, which raises IsADirectoryError for a directory.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise problem(
                f"The {label} must be a regular file owned by the service account, without "
                "group or other permissions."
            )
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(KEY_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > KEY_FILE_BYTES:
        raise problem(f"The {label} is too large.")
    try:
        data = json.loads(raw, object_pairs_hook=unique_members)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise problem(f"The {label} is not JSON with unique member names.") from None
    if not isinstance(data, dict) or set(data) != {"active", "keys"}:
        raise problem(f'The {label} holds exactly "active" and "keys".')
    active, entries = data["active"], data["keys"]
    if not isinstance(entries, dict) or not 1 <= len(entries) <= max_keys:
        raise problem(f'"keys" maps 1 to {max_keys} key IDs to keys.')
    for key_id, value in entries.items():
        if not KEY_ID.match(key_id) or not isinstance(value, str):
            raise problem(f"Key IDs hold 1 to 32 of a-z, 0-9 and -; keys are {value_form}.")
    if not isinstance(active, str) or active not in entries:
        raise problem('"active" names one of the keys.')
    return active, dict(entries)


@contextmanager
def locked(path, *, timeout=None):
    """Hold an exclusive lock for a read-modify-write of the key file at `path`.

    The lock is a separate file beside it (`.NAME.lock`), because each write replaces the key
    file's inode. Waits at most `timeout` seconds (default `LOCK_SECONDS`), then raises
    `TimeoutError`; other failures raise `OSError`. Readers do not lock: replacement is atomic.
    """
    lock_path = path.with_name(f".{path.name}.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + (LOCK_SECONDS if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("key file lock") from None
                time.sleep(LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(fd)


def write(path, active, entries):
    """Replace the key file atomically with mode 0600: a reader sees the old or the new file.

    The temporary file is created in the same directory, synced and renamed over the target,
    then the directory is synced so the rename survives a crash. Raises `WriteError`, without
    the path, when any step fails.
    """
    data = json.dumps({"active": active, "keys": entries}, indent=2, sort_keys=True).encode() + b"\n"
    if len(data) > KEY_FILE_BYTES:
        raise ValueError("key file too large")
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    except OSError:
        raise WriteError("create the temporary file", visible=False) from None
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException as error:
        Path(tmp).unlink(missing_ok=True)
        if isinstance(error, OSError):
            raise WriteError("write and rename the new file", visible=False) from None
        raise
    try:
        _sync_directory(path.parent)
    except OSError:
        raise WriteError("sync the directory after the rename", visible=True) from None


def _sync_directory(directory):
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
