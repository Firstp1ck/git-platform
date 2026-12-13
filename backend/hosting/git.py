import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition

from django.conf import settings

from .errors import GIT_LIMIT, Limit, Unavailable

READ_TIMEOUT = 10
HTTP_TIMEOUT = 60


_workers = Condition()
_active = set()
_stopping = False


def _terminate_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def drain():
    # Waitress workers are daemon threads. Git has a separate process
    # group and may still be writing refs when Waitress finishes shutdown.
    global _stopping
    with _workers:
        _stopping = True
        if not _workers.wait_for(lambda: not _active, timeout=HTTP_TIMEOUT + 1):
            for child in _active:
                _terminate_group(child)
            if not _workers.wait_for(lambda: not _active, timeout=5):
                raise RuntimeError("Git shutdown did not finish. Do not start a backup.")


@contextmanager
def _running(command, environment, stream, pass_fds):
    with _workers:
        if _stopping:
            raise Unavailable("Server shutdown")
        process = subprocess.Popen(
            command,
            env=environment,
            cwd=settings.DATA,
            stdin=stream,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=pass_fds,
        )
        _active.add(process)
    try:
        with process:
            try:
                yield process
            except BaseException:
                _terminate_group(process)
                raise
    finally:
        with _workers:
            _active.remove(process)
            _workers.notify_all()


def repository_path(repo):
    from .models import Repository, Space

    if isinstance(repo, Space):
        return opaque_store("spaces", repo.pk)
    if isinstance(repo, Repository):
        mode = checked_mode(repo)
        if mode.mode == "hybrid":
            return opaque_store("hybrid", mode.store)
    path = settings.DATA / "repos" / f"{repo.pk}.git"
    if path.is_symlink():
        raise Unavailable("Repository lookup")
    return path


def checked_mode(repo):
    mode = getattr(repo, "mode_record", None)
    if (
        not mode
        or mode.move
        or (mode.mode == "hybrid" and (not settings.HYBRID_ENABLED or repo.visibility != "public"))
        or (mode.mode != "hybrid" and mode.mode != repo.visibility)
    ):
        raise Unavailable("Repository transition")
    return mode


def opaque_store(root, name):
    if not settings.HYBRID_ENABLED or not re.fullmatch("[a-f0-9]{32}", name):
        raise Unavailable("Storage lookup")
    path = settings.DATA / root / f"{name}.git"
    if path.parent.is_symlink() or path.is_symlink():
        raise Unavailable("Storage lookup")
    return path


def _output(process, deadline, limit):
    chunks = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise GitTimeout()
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            if len(chunks) + len(chunk) > limit:
                raise Limit()
            chunks.extend(chunk)
    process.wait(timeout=deadline - time.monotonic())
    return bytes(chunks)


class GitTimeout(Unavailable):
    def __init__(self):
        super().__init__("Git timeout")


class GitFailure(Unavailable):
    def __init__(self, returncode):
        self.returncode = returncode
        super().__init__("Git operation")


_budget = ContextVar("git_budget", default=None)


@contextmanager
def budget(deadline, pass_fds):
    # Reconciliation can itself perform Git reads (including language
    # refreshes). All descendants must share both locks and the cutoff.
    if outer := _budget.get():
        deadline = min(deadline, outer[0])
        pass_fds = tuple(set(pass_fds).union(outer[1]))
    token = _budget.set((deadline, pass_fds))
    try:
        yield
    finally:
        _budget.reset(token)


def git(
    *args,
    repo=None,
    env=None,
    body=b"",
    limit=GIT_LIMIT,
    timeout=READ_TIMEOUT,
    missing_ok=False,
    deadline=None,
    pass_fds=(),
):
    if shared := _budget.get():
        cutoff, fds = shared
        deadline = min(cutoff, deadline if deadline is not None else time.monotonic() + timeout)
        pass_fds = tuple(set(pass_fds).union(fds))
    environment = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        **(env or {}),
    }
    if repo:
        environment["GIT_DIR"] = str(repository_path(repo))
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "gc.auto=0",
        "-c",
        "receive.fsckObjects=true",
        "-c",
        f"receive.maxInputSize={GIT_LIMIT}",
        *args,
    ]
    try:
        if deadline is None:
            deadline = time.monotonic() + timeout
        elif time.monotonic() >= deadline:
            raise GitTimeout()
        if body:
            # Spool non-empty input independently so a full output pipe cannot deadlock a push.
            with tempfile.TemporaryFile(dir=settings.DATA) as stream:
                stream.write(body)
                stream.seek(0)
                with _running(command, environment, stream, pass_fds) as process:
                    output = _output(process, deadline, limit)
        else:
            with _running(command, environment, subprocess.DEVNULL, pass_fds) as process:
                output = _output(process, deadline, limit)
    except subprocess.TimeoutExpired:
        raise GitTimeout() from None
    except OSError:
        raise Unavailable("Git operation") from None
    if missing_ok and process.returncode == 1:
        return None
    if process.returncode:
        raise GitFailure(process.returncode)
    return output


def initialize(repo):
    path = repository_path(repo)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not path.exists():
        # A failed init never publishes a partial directory. A retry after the
        # rename verifies the same repository without replacing pushed data.
        with tempfile.TemporaryDirectory(dir=path.parent) as stage:
            git(
                "init",
                "--bare",
                "--template=",
                "--initial-branch=main",
                "--object-format=sha1",
                stage,
            )
            try:
                os.rename(stage, path)
            except OSError:
                if not path.is_dir():
                    raise
    if git("rev-parse", "--is-bare-repository", repo=repo) != b"true\n":
        raise Unavailable("Repository initialization")


def oid(raw):
    if not re.fullmatch(rb"[0-9a-f]{40}\n", raw):
        raise Unavailable("Git object ID")
    return raw[:-1].decode("ascii")
