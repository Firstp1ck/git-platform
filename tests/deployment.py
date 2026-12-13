"""Smoke-test a disposable installation, optionally starting in a locally built image."""

import argparse
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from acceptance import BACKEND, ROOT, git_askpass, run


@contextlib.contextmanager
def native(env):
    process = subprocess.Popen(["sh", "../deploy/run", "web"], cwd=BACKEND, env=env)
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Web service exited during startup.")
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", int(env["GIT_PLATFORM_PORT"]))) == 0:
                    break
            time.sleep(0.1)
        else:
            raise RuntimeError("Web service did not start.")
        run(sys.executable, ROOT / "deploy/health.py", env=env)
        yield
    finally:
        process.terminate()
        try:
            process.wait(timeout=95)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise


@contextlib.contextmanager
def compose(folder, env, image):
    override = folder / "image.json"
    override.write_text(
        json.dumps({"services": {"web": {"image": image, "pull_policy": "never"}}})
    )

    def invoke(*args, **kwargs):
        return run(
            "docker",
            "compose",
            "-p",
            project,
            "--env-file",
            folder / ".env",
            "-f",
            ROOT / "compose.yaml",
            "-f",
            override,
            *args,
            env=env,
            timeout=120,
            **kwargs,
        )

    project = "gp-test-" + uuid.uuid4().hex[:12]
    try:
        invoke("run", "--rm", "-T", "web", "migrate", "--noinput")
        invoke("up", "--no-build", "--wait", "--wait-timeout", "40")
        yield
    finally:
        invoke("down")


def exercise(folder, image):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    data = folder / "private"
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "COMPOSE_"))
    }
    env = dict(clean, GIT_PLATFORM_DATA=str(data), GIT_PLATFORM_PORT=port)
    app = folder / "app"
    app.mkdir()
    deploy = app / "deploy"
    deploy.mkdir()
    setup = shutil.copy(ROOT / "deploy/configure", deploy)
    run(setup, env=dict(env, GIT_PLATFORM_DATA=str(app / "data")), denied=True)
    run(setup, env=env)
    config = app / ".env"
    original = config.read_bytes()
    run(setup, env=env, denied=True)
    assert config.read_bytes() == original and data.stat().st_mode & 0o777 == 0o700
    assert config.stat().st_mode & 0o777 == 0o600

    def manage(*args, **kwargs):
        return run("sh", "../deploy/run", *args, cwd=BACKEND, env=env, **kwargs)

    assert "Missing database" in manage("job", "scan-1", denied=True)
    assert not list(data.iterdir())
    if image:
        first = compose(app, clean, image)
    else:
        manage("migrate", "auth", "--noinput")
        assert "Schema check failed" in manage("job", "merge-1", denied=True)
        manage("migrate", "--noinput")
        first = native(env)

    with first:
        manage(
            "create_user",
            "alice",
            "--password-stdin",
            stdin=secrets.token_hex(32) + "\n",
        )
        client = dict(
            clean,
            HOME=str(folder),
            GIT_PLATFORM_URL="http://127.0.0.1:" + port,
            GIT_PLATFORM_TOKEN=manage("issue_token", "alice"),
            TEST_ACTOR="alice",
            GIT_ASKPASS=git_askpass(folder),
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            LC_ALL="C",
        )
        repo = json.loads(
            run(
                sys.executable,
                ROOT / "cli/gp.py",
                "--json",
                "repo",
                "create",
                "relay",
                env=client,
                cwd=folder,
            )
        )
        url = repo["clone_url"]
        assert url == client["GIT_PLATFORM_URL"] + "/git/alice/relay.git"
        source = folder / "source"

        def git(*args):
            return run("git", *args, env=client, cwd=folder)

        git("init", "-b", "main", source)
        (source / "README.md").write_text("First deployment\n")
        git("-C", source, "add", ".")
        git(
            "-C",
            source,
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=a@example.invalid",
            "commit",
            "-m",
            "First commit",
        )
        git("-C", source, "push", url, "main")
        tip = git("-C", source, "rev-parse", "HEAD")

    key = data / "secret_key"
    saved = key.rename(folder / "saved-key")
    assert "Missing installation key" in manage("migrate", "--noinput", denied=True)
    assert not key.exists()
    saved.rename(key)
    manage("migrate", "--noinput")
    for job in ["merge", "scan", "mirror"]:
        manage("job", job + "-1")
    for job in ["runner-1", "delivery-1", "merge-0", "unknown-1"]:
        manage("job", job, denied=True)
    with native(env):
        git("clone", url, "copy")
        assert git("-C", "copy", "rev-parse", "HEAD") == tip
    with native(dict(env, GIT_PLATFORM_HTTPS_ORIGIN="https://git.example.test:9443")):
        run(sys.executable, ROOT / "deploy/health.py", env=env, denied=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--compose-image", help="Use this local image for the initial deployment."
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp), args.compose_image)
    print("Deployment, Git persistence, workers and HTTPS origin passed.")
