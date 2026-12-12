"""Run against a fresh, disposable installation with the built frontend."""

import argparse
import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv/bin/python"
MANAGE = [PYTHON, BACKEND / "manage.py"]


def run(*args, env, cwd=ROOT, stdin=None, denied=False, timeout=30):
    result = subprocess.run(
        args,
        check=False,
        input=stdin,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if denied:
        assert result.returncode != 0, f"{args[0]} unexpectedly succeeded"
        return result.stderr
    if result.returncode:
        raise RuntimeError(
            f"{args[0]} exited {result.returncode}: {result.stderr[-1000:]}"
        )
    return result.stdout.strip()


@contextlib.contextmanager
def server(env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [*MANAGE, "serve", "--port", str(port)],
        env=env,
        cwd=BACKEND,
        start_new_session=True,
    )
    try:
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with client.open(url + "/api/v1/session", timeout=1) as response:
                    assert json.load(response)["user"] is None
                break
            except urllib.error.URLError:
                time.sleep(0.1)
        else:
            raise RuntimeError("Local test server did not become ready")
        yield url
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=75)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                raise
            if process.returncode:
                raise RuntimeError("The test server did not shut down cleanly")


def exercise(folder, browser, screenshots):
    env = {
        key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG") if key in os.environ
    }
    env.update(
        GIT_PLATFORM_DATA=str(folder / "data"),
        HOME=str(folder),
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    manage("migrate", "--noinput")
    passwords = {name: secrets.token_urlsafe(24) for name in ("alice", "bob")}
    tokens = {}
    for name, password in passwords.items():
        manage("create_user", name, "--password-stdin", stdin=password + "\n")
        tokens[name] = manage("issue_token", name)
        assert tokens[name] and "\n" not in tokens[name]

    ask = folder / "askpass"
    ask.write_text("""#!/bin/sh
case "$1" in
    Username*) echo "$TEST_ACTOR" ;;
    Password*) echo "$GIT_PLATFORM_TOKEN" ;;
    *) exit 1 ;;
esac
""")
    ask.chmod(0o700)

    def git(*args, actor="alice", denied=False):
        return run(
            "git",
            *args,
            cwd=folder,
            denied=denied,
            env=dict(
                env,
                GIT_ASKPASS=str(ask),
                TEST_ACTOR=actor,
                GIT_PLATFORM_TOKEN=tokens[actor],
            ),
        )

    def cli(*args, actor="alice", error=None):
        out = run(
            sys.executable,
            ROOT / "cli/gp.py",
            "--json",
            *args,
            env=dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=tokens[actor]),
            denied=error is not None,
        )
        if error is not None:
            # Review writes also emit a request ID before the final error.
            assert json.loads(out.splitlines()[-1])["code"] == error
            return None
        return json.loads(out)

    with server(env) as url:
        repo = cli("repo", "create", "relay")
        rid = str(repo["id"])
        assert repo["clone_url"] == url + "/git/alice/relay.git"
        assert cli("repo", "list", actor="bob")["items"] == []
        assert cli("branches", rid)["items"] == []
        git("init", "-b", "main", "source")
        source = folder / "source"
        git("-C", "source", "config", "user.name", "Alice")
        git("-C", "source", "config", "user.email", "alice@example.invalid")
        git("-C", "source", "remote", "add", "origin", repo["clone_url"])
        (source / "sample.bin").write_bytes(os.urandom(2 * 1024 * 1024))
        (source / "src").mkdir()
        path = "src/retry.py"
        file = source / path
        original = "def retry(response):\n    return response.status >= 500\n"
        updated = original.replace(
            "response.status >=", "response.status == 429 or response.status >="
        )
        file.write_text(original)
        git("-C", "source", "add", ".")
        git("-C", "source", "commit", "-m", "Add retry policy")
        git("-C", "source", "-c", "http.postBuffer=65536", "push", "origin", "main")
        main = git("-C", "source", "rev-parse", "HEAD")
        git("-C", "source", "switch", "-c", "fix/http")
        file.write_text(updated)
        (source / "README.md").write_text("# Relay\n\nRetry rate-limited requests.\n")
        git("-C", "source", "add", ".")
        git("-C", "source", "commit", "-m", "Retry rate-limited requests")
        git("-C", "source", "push", "origin", "fix/http")
        head = git("-C", "source", "rev-parse", "HEAD")
        manage("grant", "alice/relay", "bob", "reader")
        git("clone", repo["clone_url"], "review", actor="bob")
        assert git("-C", "review", "rev-parse", "HEAD") == main
        assert git("-C", "review", "rev-parse", "origin/fix/http") == head
        assert (folder / "review/sample.bin").read_bytes() == (
            source / "sample.bin"
        ).read_bytes()
        git(
            "-C",
            "review",
            "push",
            "origin",
            "HEAD:refs/heads/check",
            actor="bob",
            denied=True,
        )
        for branch, expected in (("main", original), ("fix/http", updated)):
            assert (
                cli("blob", rid, "--ref", branch, "--path", path, actor="bob")["text"]
                == expected
            )
        print(
            "Authenticated Git transfer, reader permissions and branch browsing passed."
        )

        create = [
            "pr",
            "create",
            rid,
            "--base",
            "main",
            "--head",
            "fix/http",
            "--title",
            "Retry rate-limited requests",
            "--body",
            "Handle HTTP 429.",
            "--request-id",
            str(uuid.uuid4()),
        ]
        pull = cli(*create)
        assert cli(*create) == pull
        number = str(pull["number"])
        comparison = cli("pr", "files", rid, number, actor="bob")
        assert set(comparison["files"]) == {path, "README.md"}
        assert comparison["revision"] == {
            "base_oid": main,
            "head_oid": head,
            "merge_base_oid": main,
        }
        tips = ["--base-oid", main, "--head-oid", head]
        patch = cli("pr", "patch", rid, number, "--path", path, *tips, actor="bob")
        assert patch["text"].strip() == git(
            "-C", "source", "diff", main, head, "--", path
        )
        comment = [
            "pr",
            "comment",
            rid,
            number,
            *tips,
            "--body",
            "Please cover the retry limit.",
            "--request-id",
            str(uuid.uuid4()),
        ]
        saved = cli(*comment, actor="bob")
        assert saved["author"] == "bob" and saved["head_oid"] == head

        if browser:
            run(
                "node",
                ROOT / "tests/browser.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "rid": rid,
                        "number": number,
                        "password": passwords["alice"],
                        "screenshots": str(screenshots) if screenshots else None,
                    }
                ),
                timeout=75,
            )
            comments = cli("pr", "show", rid, number, actor="bob")["comments"]
            assert len(comments) == 2 and comments[1]["author"] == "alice"
            assert comments[1]["head_oid"] == head
            assert comments[1]["body"] == "I will add a test for the retry limit."
            pulls = cli("pr", "list", rid, actor="bob")["items"]
            web = next(
                p for p in pulls if p["title"] == "Review the retry policy from the web"
            )
            web_number = str(web["number"])
            assert (
                cli("pr", "patch", rid, web_number, "--path", path, *tips, actor="bob")
                == patch
            )
            cli(
                "pr",
                "comment",
                rid,
                web_number,
                *tips,
                "--body",
                "Reviewed in the CLI.",
                actor="bob",
            )
            print(
                "Web sign-in, history, cross-client review and lost acknowledgement passed."
            )

        file.write_text(updated + "\n# Retry server failures and rate limits.\n")
        git("-C", "source", "commit", "-am", "Clarify retry policy")
        git("-C", "source", "push", "origin", "fix/http")
        git("-C", "review", "fetch", actor="bob")
        assert cli(*comment, actor="bob") == saved
        cli(*comment[:-1], str(uuid.uuid4()), actor="bob", error="revision_changed")
        discussion = cli("pr", "show", rid, number)["comments"]
        assert [c for c in discussion if c["author"] == "bob"] == [saved]
        print("Native diff, revision-bound comments and replay after a push passed.")
        if browser:
            run(
                "node",
                ROOT / "tests/browser.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "rid": rid,
                        "number": web_number,
                        "password": passwords["bob"],
                        "revokeIn": env["GIT_PLATFORM_DATA"],
                    }
                ),
                timeout=35,
            )
            print("Access loss cleared the open private discussion and unsent draft.")
        else:
            manage("revoke", "alice/relay", "bob")
        cli(*comment, actor="bob", error="repository_not_found")
        git("-C", "review", "fetch", actor="bob", denied=True)
        assert cli("repo", "list", actor="bob")["items"] == []
        assert git("-C", "source", "ls-remote", "origin", "refs/heads/main").startswith(
            main
        )
        print("Grant removal denied replay and fetch. Owner retained access.")

    backup = folder / "restored"
    shutil.copytree(env["GIT_PLATFORM_DATA"], backup)
    env["GIT_PLATFORM_DATA"] = str(backup)
    with server(env) as url:
        assert cli("pr", "show", rid, number)["comments"] == discussion
        assert git(
            "ls-remote", url + "/git/alice/relay.git", "refs/heads/main"
        ).startswith(main)
        assert cli("repo", "list", actor="bob")["items"] == []
        print("Stopped-server restore preserved comments, refs and access.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if not PYTHON.is_file():
        parser.error("Install the backend dependencies first")
    with tempfile.TemporaryDirectory(prefix="git-accept-") as temp:
        exercise(Path(temp), args.browser, args.screenshots)
