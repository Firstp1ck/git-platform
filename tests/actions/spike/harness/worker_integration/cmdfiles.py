"""Command files (GITHUB_OUTPUT, GITHUB_ENV, ...) across the Worker/workload boundary.

The Worker creates each command file in its own temp directory and parses it
after the step. The step must not reach the Worker's directory, so the
supervisor creates a fresh empty file at the same path in the workload's
temp directory before launch and, only after cleanup of the step was
verified, copies the content back into the Worker's file.

Both trees are seen by the supervisor under different roots. Every open
uses O_NOFOLLOW on every component (wiproto.read_regular), staging uses
O_EXCL so a planted file or link fails the launch, and the copy is capped at
COMMAND_FILE_MAX bytes. The digest of what was copied is recorded so the
validator can compare it with the frozen expectation instead of believing
the Worker's parsed outputs.
"""

import hashlib
import os
import stat

import wiproto
from wiproto import Refused

COMMAND_FILE_MAX = 1024 * 1024


def _under(root, path):
    return root.rstrip("/") + path


def _open_parent(root, path):
    """Open the parent directory of root+path without following links."""
    parts = [p for p in path.split("/") if p]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    # The empty root is the supervisor's own view ("/"): copy_back(wtree, "", ...) targets the Worker's files.
    fd = os.open(root or "/", flags)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except OSError:
        os.close(fd)
        raise
    return fd, parts[-1]


def stage(workload_root, files, uid, gid, mkdirs=True):
    """Create each command file empty in the workload tree. Raises Refused on any collision."""
    for key, path in sorted(files.items()):
        if mkdirs:
            os.makedirs(_under(workload_root, os.path.dirname(path)), mode=0o755, exist_ok=True)
        try:
            dirfd, leaf = _open_parent(workload_root, path)
        except OSError as error:
            raise Refused("command_file_stage_failed", f"{key}: {error.strerror}") from None
        try:
            fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                         dir_fd=dirfd)
        except OSError as error:
            raise Refused("command_file_stage_failed", f"{key}: {error.strerror}") from None
        finally:
            os.close(dirfd)
        try:
            if uid is not None:
                os.fchown(fd, uid, gid)
        finally:
            os.close(fd)


def copy_back(workload_root, worker_root, files):
    """Copy staged files back to the Worker's files. Returns {key: {size, sha256} | {error}}.

    Called only after the step's cleanup was verified, so nothing in the
    workload can still write. A file that is missing, not regular, too large
    or reached through a link is reported and not copied; the Worker then
    sees an empty file, which is how a step without outputs looks.
    """
    observed = {}
    for key, path in sorted(files.items()):
        try:
            data = wiproto.read_regular(_under(workload_root, path), COMMAND_FILE_MAX)
        except Refused as refusal:
            observed[key] = {"error": refusal.reason}
            continue
        try:
            dirfd, leaf = _open_parent(worker_root, path)
            try:
                fd = os.open(leaf, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_TRUNC, dir_fd=dirfd)
            finally:
                os.close(dirfd)
        except OSError as error:
            observed[key] = {"error": f"worker_file:{error.strerror}"}
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                observed[key] = {"error": "worker_file_not_regular"}
                continue
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)
        observed[key] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return observed
