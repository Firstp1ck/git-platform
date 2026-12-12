import os
import selectors
import signal
import subprocess
import tempfile
import time

from django.conf import settings

from .errors import GIT_LIMIT, Limit, Unavailable

READ_TIMEOUT = 10
HTTP_TIMEOUT = 60


def repository_path(repo):
    path = settings.DATA / "repos" / f"{repo.pk}.git"
    if path.is_symlink():
        raise Unavailable("Repository lookup")
    return path


def _output(process, deadline, limit):
    chunks = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise Unavailable("Git timeout")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            if len(chunks) + len(chunk) > limit:
                raise Limit()
            chunks.extend(chunk)
    process.wait(timeout=deadline - time.monotonic())
    return bytes(chunks)


def git(
    *args, repo=None, env=None, body=b"", limit=GIT_LIMIT, timeout=READ_TIMEOUT, missing_ok=False
):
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
        # Spool input independently so a full output pipe cannot deadlock a push.
        with tempfile.TemporaryFile(dir=settings.DATA) as stream:
            if body:
                stream.write(body)
                stream.seek(0)
            with subprocess.Popen(
                command,
                env=environment,
                cwd=settings.DATA,
                stdin=stream,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as process:
                try:
                    output = _output(process, time.monotonic() + timeout, limit)
                except BaseException:
                    # http-backend can still have upload-pack or receive-pack children.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise
    except (OSError, subprocess.TimeoutExpired):
        raise Unavailable("Git operation") from None
    if missing_ok and process.returncode == 1:
        return None
    if process.returncode:
        raise Unavailable("Git operation")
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
