"""Exercise the launcher in a disposable checkout with a local TLS peer."""

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError
from uuid import uuid4

from acceptance import ROOT, git_askpass, run
from identity import Session
from integrations import verify_event
from mirror_peer import ADDRESS, HOST, PATH, Peer, peer

KEY = bytes(range(32))


class Receiver(Peer):
    def do_POST(self):
        if self.path != "/notify":
            return super().do_POST()
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.event = verify_event(body, self.headers, KEY)
        self.send_response(204)
        self.end_headers()


def checkout(site, port):
    for name in (
        ".gitignore",
        "start.sh",
        "backend/manage.py",
        "backend/uv.lock",
        "backend/pyproject.toml",
        "frontend/package.json",
        "frontend/bun.lock",
        "frontend/index.html",
        "frontend/tsconfig.json",
        "scripts/setup.sh",
        "scripts/demo.py",
    ):
        (site / name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT / name, site / name)
    for name in ("backend/hosting", "frontend/src"):
        shutil.copytree(
            ROOT / name,
            site / name,
            ignore=shutil.ignore_patterns("__pycache__", "tests"),
        )
    run("git", "init", "-q", site, env=os.environ)
    # Route both outbound workers to the fixture in this copy only. The peer
    # rejects DNS and all other connections, preserving real TLS and signing.
    manage = site / "backend/manage.py"
    manage.write_text(
        f"""
import os, sys
if sys.argv[1] in ("sync_mirrors", "deliver_events"):
    sys.path.insert(0, {str(ROOT / "tests")!r})
    from mirror_peer import loopback
    loopback({port})
    os.environ["SSL_CERT_FILE"] = {str(site.parent / "test.pem")!r}
"""
        + manage.read_text()
    )


@contextmanager
def running(site, stop):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        GIT_PLATFORM_DATA=str(site.parent / "forbidden"),
        GIT_PLATFORM_HTTPS_ORIGIN="invalid",
    )
    with (site.parent / "demo.log").open("w+") as log:
        process = subprocess.Popen(
            ["./start.sh", str(port)],
            cwd=site,
            env=env,
            start_new_session=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 320
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    owner = Session(origin)
                    break
                except URLError:
                    time.sleep(0.2)
            else:
                raise AssertionError("Demo failed to start")
            owner.login("demo", "demo")
            assert "already running" in run("./start.sh", str(port), cwd=site, env=env, denied=True)
            yield owner
        except BaseException:
            log.seek(0)
            print(log.read()[-1200:])
            raise
        finally:
            if process.poll() is None:
                os.killpg(process.pid, stop)
            try:
                process.wait(timeout=40)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                raise
        assert process.returncode == 0
        with socket.socket() as sock:
            sock.settimeout(1)
            assert sock.connect_ex(("127.0.0.1", port)) != 0


def wait(get, ready):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        item = get()
        if ready(item):
            return item
        time.sleep(0.25)
    raise AssertionError(item)


def push(owner, folder):
    repo = owner.api("/repos", {"name": "relay"})
    token = owner.api(
        "/account/tokens",
        {
            "scope": "write",
            "password": "demo",
            "repo_id": "1",
            "issuance_id": str(uuid4()),
        },
    )
    env = dict(
        os.environ,
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        TEST_ACTOR="demo",
        GIT_ASKPASS=git_askpass(folder),
        GIT_PLATFORM_TOKEN=token["token"],
    )

    def git(*args):
        return run("git", *args, env=env, cwd=folder)

    git("init", "-b", "main")
    git("config", "user.name", "Demo")
    git("config", "user.email", "demo@example.invalid")
    git("commit", "--allow-empty", "-m", "Demo")
    git("switch", "-c", "topic")
    (folder / "guide").write_text("Example")
    git("add", "guide")
    git("commit", "-m", "Add guide")
    git("push", repo["clone_url"], "main", "topic")
    owner.api(
        "/repos/1/pulls",
        {
            "title": "Add guide",
            "body": "",
            "base": "main",
            "head": "topic",
            "request_id": str(uuid4()),
        },
    )
    owner.api(
        "/repos/1/pulls/1/queue",
        {
            "base_oid": git("rev-parse", "main"),
            "head_oid": git("rev-parse", "topic"),
            "generation": "1",
            "method": "squash",
            "request_id": str(uuid4()),
        },
    )
    attempt = wait(
        lambda: owner.api("/repos/1/merges")["items"][0],
        lambda a: a["status"] not in ("waiting", "publishing"),
    )
    assert attempt["status"] == "merged", attempt
    git("fetch", repo["clone_url"], "main")
    return git("rev-parse", "FETCH_HEAD")


def exercise(owner, demo, remote, http, oid):
    assert owner.api("/account/appearance")["user"] == "demo"
    assert owner.api("/themes")["themes"][0]["id"] == "shared:harbor"
    assert len(owner.api("/repos/1/advice-policy")["available"]) == 6
    path = "/repos/1/mirrors"
    listing = owner.api(path)
    assert listing["custom"] and listing["configuration"] == "ready"
    shared = {"host": HOST, "port": 443, "address": ADDRESS, "generation": 1}
    target = dict(
        shared,
        name="archive",
        repo_id=1,
        direction="push",
        path=PATH,
        username="example",
        token="test-only",
    )
    (demo / "config/mirrors.json").write_text(json.dumps({"remotes": [target]}))
    (approved,) = owner.api(path)["remotes"]
    data = json.loads((ROOT / "wiki/fixtures/mirrors.json").read_text())["create"]
    owner.api(
        path,
        dict(
            data,
            repository="demo/relay",
            revision=approved["revision"],
            branches="main",
            on_push="no",
        ),
    )

    def mirror():
        return owner.api(path)["items"][0]

    preview = wait(mirror, lambda r: r["state"] == "review")
    assert not http.pushes
    owner.api(
        path + "/1/approve",
        {
            "request_id": str(uuid4()),
            "version": str(preview["version"]),
            "digest": preview["digest"],
            "confirm": "exact",
        },
    )
    wait(mirror, lambda r: r["state"] == "active")
    assert run("git", "rev-parse", "main", cwd=remote, env=os.environ) == oid

    manifest = {
        "manifestVersion": 1,
        "title": "Build",
        "description": "Receive results",
        "version": "1",
        "allowedEvents": ["run.completed"],
    }
    receiver = dict(shared, name="build", path="/notify", key=KEY.hex(), manifest=manifest)
    (demo / "config/destinations.json").write_text(json.dumps({"destinations": [receiver]}))
    base = "/repos/1/integrations/"
    assert owner.api(base + "extensions")["destinations"][0]["manifest"] == manifest
    hooks = owner.api(base + "hooks")
    owner.api(
        base + "hooks",
        dict(
            hooks["destinations"][0],
            generation="1",
            visibility="private",
            visibility_version="0",
            events="run.completed",
            request_id=str(uuid4()),
        ),
    )
    workflow = {
        "branch": "main",
        "triggers": ["branch"],
        "interval": 0,
        "steps": [
            {
                "name": "check",
                "argv": ["/usr/bin/cp", "guide", "/tmp/build.txt"],
                "seconds": 5,
                "artifact": {"filename": "build.txt"},
            }
        ],
    }
    path = "/repos/1/automation/workflows"
    owner.api(
        path,
        {
            "name": "verify",
            "version": "0",
            "definition": json.dumps(workflow),
            "request_id": str(uuid4()),
        },
    )
    runs = wait(
        lambda: owner.api("/repos/1/automation/runs")["items"],
        lambda rows: rows and rows[0]["status"] not in ("waiting", "running"),
    )
    assert runs[0]["status"] == "success", runs
    artifacts = "/repos/1/automation/runs/1/artifacts"
    (artifact,) = owner.api(artifacts)["items"]
    assert artifact["filename"] == "build.txt" and artifact["audience"] == "members"
    with owner.http.open(
        owner.origin + "/api/v1" + artifacts + "/1/content", timeout=8
    ) as response:
        assert response.read() == b"Example"
    assert any(p.is_file() for p in (demo / "data/artifacts/1").iterdir())
    wait(
        lambda: owner.api(base + "deliveries")["items"],
        lambda rows: rows and rows[0]["status"] == "delivered",
    )
    assert http.event["event"] == "run.completed"


def main(folder):
    site = folder / "checkout"
    demo = site / "demo"
    client = folder / "client"
    client.mkdir()
    with peer(folder, os.environ, "test-only", Receiver) as (http, remote):
        checkout(site, http.server_port)
        before = set(site.rglob("*"))
        with running(site, signal.SIGINT) as owner:
            exercise(owner, demo, remote, http, push(owner, client))
        with running(site, signal.SIGTERM) as owner:
            assert owner.api("/repos/1/automation/runs/1/artifacts")["items"][0]["size"] == 7
            assert owner.api("/repos/1/mirrors")["items"][0]["available"]
            assert owner.api("/repos/1/integrations/hooks")["items"][0]["active"]
        assert (demo / "data/format-2/platform.sqlite3").is_file()
        backend = demo / "app/backend"
        refusal = run(
            backend / ".venv/bin/python", "-B", backend / "manage.py", "migrate", "hosting", "0016",
            env={**os.environ, "GIT_PLATFORM_DATA": str(demo / "data")},
            denied=True,
        )
        assert "Restore the offline backup to remove workflow artifacts." in refusal, refusal
        assert not (folder / "forbidden").exists()
        assert all(p.is_relative_to(demo) for p in set(site.rglob("*")) - before)
        print(
            "Demo startup, Git, queued merge, mirror approval, workflow scan, private artifact, delivery, restart and shutdown passed."
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory))
