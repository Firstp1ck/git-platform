"""Measure protected pushes and exercise a host crash on a disposable Linux installation."""

import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from acceptance import BACKEND, MANAGE, git_askpass, run, server
from identity import Session


def observe():
    # Test-only entry point. Serve through the normal management command.
    import runpy
    from contextlib import contextmanager

    sys.path.insert(0, str(BACKEND))
    os.environ["DJANGO_SETTINGS_MODULE"] = "hosting.settings"
    import django

    django.setup()
    from django.http import HttpResponse
    from hosting import transport

    data = Path(os.environ["GIT_PLATFORM_DATA"])
    original = transport.smart_http
    lock = transport.locked
    durations = []

    @contextmanager
    def measure_lock(repo):
        with lock(repo) as work:
            start = time.monotonic()
            yield work
        durations.append(time.monotonic() - start)

    transport.locked = measure_lock

    def timed(request, owner, name, endpoint, *, pk=None):
        assert pk is None, "This benchmark measures ordinary repository pushes."
        if endpoint != "git-receive-pack":
            return original(request, owner, name, endpoint)
        start = time.monotonic()
        response = original(request, owner, name, endpoint)
        elapsed = time.monotonic() - start
        (data / "timing").write_text(
            json.dumps([len(request.body), elapsed, durations.pop()])
        )
        # Simulate a gateway losing Git's reply after the real ref update.
        if (data / "lose-reply").exists():
            with (data / "lost-replies").open("ab") as log:
                log.write(b"1")
            return HttpResponse(status=502)
        return response

    transport.smart_http = timed
    if (data / "interrupt-after-receive").exists():
        execute = transport.git

        def stop_after_update(*args, **kwargs):
            result = execute(*args, **kwargs)
            if kwargs.get("env", {}).get("PATH_INFO", "").endswith("/git-receive-pack"):
                # Git returned, but the host has yet to persist its observation.
                (data / "receive-finished").touch()
                os._exit(86)
            return result

        transport.git = stop_after_update
    if (data / "pause").exists():
        # Hold back the incoming pack, leaving the actual receive-pack process
        # blocked on its input. The test driver owns the FIFO's write end.
        launch = subprocess.Popen

        def delayed(command, **kwargs):
            env = kwargs.get("env", {})
            if env.get("PATH_INFO", "").endswith("/git-receive-pack"):
                with (data / "pause").open("rb", buffering=0) as stream:
                    kwargs["stdin"] = stream
                    process = launch(command, **kwargs)
                (data / "writer").write_text(f"{os.getpid()} {process.pid}")
                return process
            return launch(command, **kwargs)

        subprocess.Popen = delayed
    sys.argv[0] = str(BACKEND / "manage.py")
    runpy.run_path(sys.argv[0], run_name="__main__")


def seed(folder, env, git):
    history = folder / "history"
    git("init", "--bare", "--initial-branch=main", history)
    with tempfile.TemporaryFile(dir=folder) as stream:
        for i in range(100_000):
            stream.write(
                f"commit refs/heads/main\ncommitter Test <test@example.invalid> "
                f"{1600000000 + i} +0000\ndata 4\nedit\nM 100644 inline number\ndata 6\n{i:06d}\n\n".encode()
            )
        stream.write(b"done\n")
        stream.seek(0)
        subprocess.run(
            ["git", "-C", history, "fast-import", "--quiet", "--done"],
            stdin=stream,
            check=True,
            timeout=90,
            env=env,
        )
    assert git("-C", history, "rev-list", "--count", "main") == "100000"
    assert "in-pack: 300000\n" in git("-C", history, "count-objects", "-v")
    return history


def measure(folder, data, env, git, password):
    history = seed(folder, env, git)
    with server(env, launcher=Path(__file__).resolve()) as url:
        session = Session(url)
        session.login("alice", password)
        for name in ["control", "protected", "large"]:
            repo = session.api("/repos", {"name": name})
            rid = repo["id"]
            bare = data / f"repos/{rid}.git"
            work = folder / name
            git("clone", "--local", history, work)
            if name == "large":
                (work / "random").write_bytes(os.urandom(65 * 1024**2))
                git("-C", work, "add", "random")
                git("-C", work, "commit", "-m", "History above the per-push budget")
            git("-C", work, "push", bare, "main")
            base = git("-C", work, "rev-parse", "HEAD")
            assert (
                git("-C", bare, "for-each-ref", "--format=%(refname)")
                == "refs/heads/main"
            )
            if name != "control":
                session.api(
                    f"/repos/{rid}/merge-policy",
                    {
                        "branch": "main",
                        "version": "0",
                        "protected": "true",
                        "approvals": "0",
                        "checks": "",
                        "queue_only": "false",
                        "request_id": str(uuid4()),
                    },
                )
            (work / "file").write_text("small\n")
            git("-C", work, "add", "file")
            git("-C", work, "commit", "-m", "First topic")
            git("-C", work, "push", repo["clone_url"], "HEAD:refs/heads/topic")
            size, elapsed, held = json.loads((data / "timing").read_text())
            assert git("-C", bare, "rev-parse", "main") == base
            assert git("-C", bare, "rev-parse", "topic") == git(
                "-C", work, "rev-parse", "HEAD"
            )
            print(
                f"{name}: {size} request bytes, {elapsed * 1000:.1f} ms receive, {held * 1000:.1f} ms holding the lock"
            )
            assert size < 2048 and 0 < held < 3 and held <= elapsed < 60


def wait_for(check, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise TimeoutError("Timed out waiting for the disposable receive process")


def writer_running(group):
    # Git may start git-http-backend directly or via the git dispatcher.
    pending = [group]
    while pending:
        pid = pending.pop()
        try:
            if os.getpgid(pid) != group:
                continue
            if b"receive-pack" in Path(f"/proc/{pid}/cmdline").read_bytes():
                return True
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text()
            pending.extend(map(int, children.split()))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def stop_writer(group):
    if group and writer_running(group):
        os.killpg(group, signal.SIGKILL)
        wait_for(lambda: not writer_running(group))


def interrupt(folder, data, env, client, git, password):
    work = folder / "stall"
    git("init", "-b", "main", work)
    git("-C", work, "commit", "--allow-empty", "-m", "Interrupted push")
    pipe = data / "pause"
    os.mkfifo(pipe)
    group = None
    with pipe.open("r+b", buffering=0) as handle:
        try:
            with server(env, launcher=Path(__file__).resolve()) as url:
                session = Session(url)
                session.login("alice", password)
                repo = session.api("/repos", {"name": "interrupted"})
                with subprocess.Popen(
                    ["git", "push", repo["clone_url"], "main"],
                    cwd=work,
                    env=client,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                ) as push:
                    try:
                        marker = data / "writer"
                        wait_for(lambda: marker.exists() and marker.stat().st_size > 0)
                        host, group = map(int, marker.read_text().split())
                        assert os.getpgid(host) == host and os.getpgid(group) == group
                        wait_for(lambda: writer_running(group))
                        os.kill(host, signal.SIGKILL)
                        assert push.wait(timeout=5) != 0
                    finally:
                        if push.poll() is None:
                            stop_writer(group)
                            handle.close()
                            os.killpg(push.pid, signal.SIGKILL)
                            push.wait(timeout=5)
            with server(env) as restarted:
                remote = repo["clone_url"].replace(url, restarted)
                error = git("-C", work, "push", remote, "main", denied=True)
                assert "503" in error and writer_running(group), error
                stop_writer(group)
                git("-C", work, "push", remote, "main")
                assert git("ls-remote", remote, "refs/heads/main").split()[0] == git(
                    "-C", work, "rev-parse", "HEAD"
                )
            print(
                "Surviving receive-pack held the lock through restart. Retry succeeded after it exited."
            )
        finally:
            stop_writer(group)


def interrupted_observation(folder, data, env, git, password):
    work = folder / "changed"
    git("init", "-b", "main", work)
    (work / "guide.py").write_text("answer = 42\n")
    git("-C", work, "add", "guide.py")
    git("-C", work, "commit", "-m", "Publish before restart")
    head = git("-C", work, "rev-parse", "HEAD")
    (data / "interrupt-after-receive").touch()
    with server(env, launcher=Path(__file__).resolve()) as url:
        session = Session(url)
        session.login("alice", password)
        repo = session.api("/repos", {"name": "changed"})
        git("-C", work, "push", repo["clone_url"], "main", denied=True)
        assert (data / "receive-finished").exists()

    (data / "interrupt-after-receive").unlink()
    rid = str(repo["id"])
    bare = data / "repos" / (rid + ".git")
    assert git("-C", bare, "rev-parse", "main") == head
    before = time.time()
    with server(env) as url:
        session = Session(url)
        session.login("alice", password)
        (pending,) = session.api("/recent?q=alice/changed")["items"]
        assert pending["languages"] is None and pending["change"] is None
        library = session.api("/library?q=alice/changed")
        assert library["unknown"] == 1 and library["items"] == [pending]
    recovered = []
    for _ in range(2):
        run(*MANAGE, "refresh_discovery", rid, cwd=BACKEND, env=env)
        with server(env) as url:
            session = Session(url)
            session.login("alice", password)
            (row,) = session.api("/recent?q=alice/changed")["items"]
            recovered.append(row["change"])
            assert row["change"]["kind"] == "push"
            assert datetime.fromisoformat(row["change"]["at"]).timestamp() <= before
            assert row["languages"] == [{"language": "python", "files": 1}]
            assert git("-C", bare, "rev-parse", "main") == head
    assert recovered[0] == recovered[1]
    print("An interrupted receive kept its original push time through two refreshes.")


def exercise(folder):
    data = folder / "data"
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(data),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    password = secrets.token_urlsafe()
    run(*MANAGE, "migrate", "--noinput", cwd=BACKEND, env=env)
    run(
        *MANAGE,
        "create_user",
        "alice",
        "--password-stdin",
        stdin=password + "\n",
        cwd=BACKEND,
        env=env,
    )
    client = dict(
        env,
        TEST_ACTOR="alice",
        GIT_ASKPASS=git_askpass(folder),
        GIT_PLATFORM_TOKEN=run(*MANAGE, "issue_token", "alice", cwd=BACKEND, env=env),
    )

    def git(*args, denied=False):
        return run(
            "git",
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=alice@example.invalid",
            *args,
            cwd=folder,
            env=client,
            timeout=70,
            denied=denied,
        )

    if "--personal" in sys.argv[1:]:
        interrupted_observation(folder, data, env, git, password)
    measure(folder, data, env, git, password)
    interrupt(folder, data, env, client, git, password)


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        observe()
    else:
        with tempfile.TemporaryDirectory(prefix="git-receive-") as temp:
            exercise(Path(temp))
