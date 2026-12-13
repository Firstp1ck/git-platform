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

from discovery import after_restart, exercise_discovery
from identity import public_access
from landing import exercise_landing

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv/bin/python"
MANAGE = [PYTHON, BACKEND / "manage.py"]


def run(*args, env, cwd=ROOT, stdin=None, denied=False, timeout=30, warnings=()):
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
    for warning in warnings:
        assert warning in result.stderr, "Missing disclosure or handoff instruction"
    return result.stdout.strip()


@contextlib.contextmanager
def server(env, *, backend=BACKEND, launcher=None, measure_memory=False):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [PYTHON, "-B", launcher or backend / "manage.py", "serve", "--port", str(port)],
        env=env,
        cwd=backend,
        start_new_session=True,
    )
    try:
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        probe = urllib.request.Request(url + "/api/v1/session")
        if origin := env.get("GIT_PLATFORM_HTTPS_ORIGIN"):
            probe.add_header("Host", origin.removeprefix("https://"))
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with client.open(probe, timeout=1) as response:
                    assert json.load(response)["user"] is None
                break
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError:
                time.sleep(0.1)
        else:
            raise RuntimeError("Local test server did not become ready")
        yield url
        if measure_memory:
            status = Path(f"/proc/{process.pid}/status").read_text()
            peak = next(
                line for line in status.splitlines() if line.startswith("VmHWM:")
            )
            print(
                f"Peak server RSS during acceptance was {int(peak.split()[1]) / 1024:.1f} MiB."
            )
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


def collaboration(cli, rid, number, tips, path, updated):
    hits = cli("search", rid, "--ref", "fix/http", "--query", "429", actor="bob")
    assert hits["oid"] == tips[3]
    assert hits["items"] == [{"path": path, "line": 2, "text": updated.splitlines()[1]}]
    assert cli("search", rid, "--ref", "main", "--query", "429")["items"] == []
    issue = cli("issue", "create", rid, "--title", "Check retry behavior", actor="bob")
    child = cli("issue", "create", rid, "--title", "Cover status 429")
    first, second = str(issue["number"]), str(child["number"])
    cli("issue", "link", rid, second, "parent", first)
    cli("issue", "link", rid, first, "blocks", second)
    cli("issue", "link", rid, first, "pull", number)
    cli("issue", "link", rid, first, "parent", second, error="relationship_conflict")
    cli("issue", "link", rid, second, "blocks", first, error="relationship_conflict")
    assert cli("issue", "list", rid, "--top-level", actor="bob")["items"] == [issue]
    assert cli("pr", "issues", rid, number, actor="bob")["items"] == [issue]
    assert cli("issue", "show", rid, second)["blocked_by"] == [int(first)]
    cli("issue", "close", rid, first, actor="bob", error="forbidden")
    close = ["issue", "close", rid, first, "--request-id", str(uuid.uuid4())]
    cli(*close)
    cli("issue", "reopen", rid, first)
    cli(*close)
    assert cli("issue", "show", rid, first)["state"] == "open"
    cli("issue", "comment", rid, first, "--body", "Linked the fix.")
    command = ["pr", "thread", rid, number, "--path", path, "--line", "2", *tips]
    old = cli(*command, "--side", "old", "--body", "Why did this change?", actor="bob")
    assert old["excerpt"] == "    return response.status >= 500"
    attempt = [
        *command,
        "--side",
        "new",
        "--body",
        "Should 429 retry?",
        "--request-id",
        str(uuid.uuid4()),
    ]
    thread = cli(*attempt, actor="bob")
    assert thread["excerpt"] == updated.splitlines()[1]
    assert cli(*attempt, actor="bob") == thread
    tid = str(thread["id"])
    reply = cli("pr", "reply", rid, number, tid, "--body", "Yes, after a delay.")
    inbox = cli("notifications", "list", actor="bob")["items"]
    notice = next(
        row
        for row in inbox
        if row["kind"] == "reply" and row["thread_id"] == thread["id"]
    )
    notice_id = str(notice["id"])
    cli("notifications", "done", notice_id, error="not_found")
    done = ["notifications", "done", notice_id, "--request-id", str(uuid.uuid4())]
    cli(*done, actor="bob")
    assert cli("notifications", "list", "--state", "done", actor="bob")["items"] == [
        dict(notice, state="done")
    ]
    cli("notifications", "restore", notice_id, actor="bob")
    cli(*done, actor="bob")
    assert notice in cli("notifications", "list", actor="bob")["items"]
    assert cli("pr", "threads", rid, number)["items"] == [
        old,
        dict(thread, replies=[reply]),
    ]
    print(
        "Literal search, linked issues, old/new anchors, inbox isolation and replay passed."
    )
    return attempt, thread, done, first


def git_askpass(folder):
    ask = folder / "askpass"
    ask.write_text("""#!/bin/sh
case "$1" in
    Username*) echo "$TEST_ACTOR" ;;
    Password*) echo "$GIT_PLATFORM_TOKEN" ;;
    *) exit 1 ;;
esac
""")
    ask.chmod(0o700)
    return str(ask)


def exercise(
    folder,
    browser,
    screenshots,
    large_fork=False,
    *,
    landing=False,
    automation=False,
    integrations=False,
    advice=False,
    tooling=False,
    personal=False,
    community=False,
    runner=False,
):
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

    ask = git_askpass(folder)

    def guest_git(*args, denied=False):
        return run("git", *args, cwd=folder, denied=denied, env=env)

    def git(*args, actor="alice", denied=False, token=None):
        return run(
            "git",
            *args,
            cwd=folder,
            denied=denied,
            env=dict(
                env,
                GIT_ASKPASS=ask,
                TEST_ACTOR=actor,
                GIT_PLATFORM_TOKEN=token or tokens[actor],
            ),
        )

    def cli(*args, actor="alice", error=None, token=None, warnings=()):
        out = run(
            sys.executable,
            ROOT / "cli/gp.py",
            "--json",
            *args,
            env=dict(
                env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token or tokens[actor]
            ),
            denied=error is not None,
            warnings=warnings,
        )
        if error is not None:
            # Review writes also emit a request ID before the final error.
            code = json.loads(out.splitlines()[-1])["code"]
            assert code == error, (args[:2], code, error)
            return None
        return json.loads(out)

    if integrations:
        from integrations import (
            check_fixtures,
            configure_destination,
            exercise_contributions,
        )

        check_fixtures()
        configure_destination(folder, env, extensions=True)
    if advice:
        import advice as review_agents

        review_agents.check_fixtures()
        review_agents.configure_routes(env)
    launcher = ROOT / "tests/receive.py" if tooling else None
    with server(env, launcher=launcher) as url:
        if community:
            from community import exercise_community

            exercise_community(
                folder,
                url,
                passwords,
                cli,
                git,
                guest_git,
                manage,
                browser,
                screenshots,
            )
            return
        if personal:
            from personal_discovery import exercise_personal

            exercise_personal(
                folder,
                url,
                passwords,
                cli,
                git,
                manage,
                browser_token=tokens["bob"] if browser else None,
                screenshots=screenshots,
            )
            return
        if tooling:
            from tooling import exercise_tooling

            exercise_tooling(
                folder,
                url,
                env,
                tokens,
                manage,
                cli,
                git,
                password=passwords["alice"] if browser else None,
                screenshots=screenshots,
            )
            return
        if advice:
            review_agents.exercise_advice(
                folder,
                url,
                passwords,
                manage,
                git,
                cli,
                env,
                tokens["bob"],
                browser=browser,
                screenshots=screenshots,
            )
            return
        if integrations:
            rid, delivery = exercise_contributions(
                url, passwords, manage, cli, git, folder
            )
            if browser:
                from identity import Session

                cookies = {}
                for actor, password in passwords.items():
                    session = Session(url)
                    session.login(actor, password)
                    cookies[actor] = [
                        {"name": c.name, "value": c.value, "url": url + "/"}
                        for c in session.cookies.cookiejar
                    ]
                run(
                    "node",
                    ROOT / "tests/browser_integrations.mjs",
                    env=os.environ,
                    stdin=json.dumps(
                        {
                            "url": url,
                            "rid": rid,
                            "delivery": delivery,
                            "cookies": cookies,
                            "screenshots": str(screenshots) if screenshots else None,
                        }
                    ),
                    timeout=60,
                )
                issue = cli("issue", "show", rid, "3")
                assert (
                    issue["author"] == "bob"
                    and issue["title"] == "Review formatter output"
                )
                assert cli("contribution", "attribution", rid, "issue", "3") == {
                    "tool": "formatter"
                }
                print(
                    "Browser moderation, CLI attribution and mobile delivery history passed."
                )
            return
        if automation:
            from automation import exercise_automation

            def process(rid):
                # Only this operator process can reach the user's scope manager.
                runtime = {
                    key: os.environ[key]
                    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
                    if key in os.environ
                }
                return run(
                    *MANAGE,
                    "process_automation",
                    rid,
                    "--limit",
                    "1",
                    cwd=BACKEND,
                    env=dict(
                        env,
                        **runtime,
                        GIT_PLATFORM_RUNNER="1",
                        TEST_HOST_ONLY="private",
                    ),
                    timeout=200,
                )

            def check_runs(rid, number, run_id, session):
                return run(
                    "node",
                    ROOT / "tests/browser_automation.mjs",
                    env=os.environ,
                    stdin=json.dumps(
                        {
                            "url": url,
                            "rid": rid,
                            "number": number,
                            "run": run_id,
                            "completed": runner,
                            "cookies": [
                                {"name": c.name, "value": c.value, "url": url + "/"}
                                for c in session.cookies.cookiejar
                            ],
                            "screenshots": str(screenshots) if screenshots else None,
                        }
                    ),
                    timeout=60,
                )

            exercise_automation(
                folder,
                url,
                passwords,
                manage,
                git,
                cli,
                process if runner else None,
                check_runs if browser else None,
            )
            return
        if landing:

            def check_merge(rid, number):
                run(
                    "node",
                    ROOT / "tests/browser_landing.mjs",
                    env=os.environ,
                    stdin=json.dumps(
                        {
                            "url": url,
                            "rid": rid,
                            "number": number,
                            "passwords": passwords,
                            "screenshots": str(screenshots) if screenshots else None,
                        }
                    ),
                    timeout=60,
                )

            exercise_landing(
                folder,
                url,
                passwords,
                tokens,
                manage,
                git,
                cli,
                check_merge if browser else None,
            )
            return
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

        thread_attempt, thread, done, first = collaboration(
            cli, rid, number, tips, path, updated
        )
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
                        "issue": first,
                        "thread": thread["id"],
                        "password": passwords["alice"],
                        "screenshots": str(screenshots) if screenshots else None,
                    }
                ),
                timeout=75,
            )
            assert any(
                row["kind"] == "issue" and row["number"] == int(first)
                for row in cli("notifications", "list", "--state", "done")["items"]
            )
            issue_comments = cli("issue", "show", rid, first, actor="bob")["comments"]
            assert [row["body"] for row in issue_comments] == [
                "Linked the fix.",
                "Verified against the current patch.",
            ]
            conversations = cli("pr", "threads", rid, number, actor="bob")["items"]
            saved_thread = next(t for t in conversations if t["id"] == thread["id"])
            assert [row["body"] for row in saved_thread["replies"]] == [
                "Yes, after a delay.",
                "I will test the delay.",
            ]
            assert saved_thread["replies"][-1]["author"] == "alice"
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
        assert cli(*thread_attempt, actor="bob") == thread
        cli(
            *thread_attempt[:-1],
            str(uuid.uuid4()),
            actor="bob",
            error="revision_changed",
        )
        tid = str(thread["id"])
        cli(
            "pr",
            "reply",
            rid,
            number,
            tid,
            "--body",
            "Original revision reviewed.",
            actor="bob",
        )
        cli("pr", "resolve", rid, number, tid, actor="bob")
        threads = cli("pr", "threads", rid, number)["items"]
        historical = next(row for row in threads if row["id"] == thread["id"])
        assert historical["head_oid"] == head and historical["state"] == "resolved"
        assert historical["replies"][-1]["body"] == "Original revision reviewed."
        print(
            "Historical thread retained its excerpt and accepted a reply after a push."
        )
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
        cli(*thread_attempt, actor="bob", error="repository_not_found")
        cli(*done, actor="bob", error="not_found")
        cli("issue", "show", rid, first, actor="bob", error="repository_not_found")
        cli(
            "search",
            rid,
            "--ref",
            "main",
            "--query",
            "retry",
            actor="bob",
            error="repository_not_found",
        )
        assert cli("notifications", "list", actor="bob") == {"items": [], "next": None}
        issue_detail = cli("issue", "show", rid, first)
        assert issue_detail["pulls"] == [int(number)]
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
        assert cli("pr", "threads", rid, number)["items"] == threads
        assert cli("issue", "show", rid, first) == issue_detail
        print("Stopped-server restore preserved comments, refs and access.")
        current = cli("repo", "list")["items"]
        restored = next(row for row in current if row["id"] == repo["id"])

        def check_web():
            run(
                "node",
                ROOT / "tests/browser_identity.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "rid": rid,
                        "number": number,
                        "password": passwords["alice"],
                        "visitorPassword": passwords["bob"],
                        "screenshots": str(screenshots) if screenshots else None,
                    }
                ),
                timeout=60,
            )

        public_access(
            url,
            restored,
            number,
            cli,
            git,
            guest_git,
            passwords,
            comment,
            done,
            check_web if browser else None,
        )
        # The account recovery check invalidated every earlier Bob credential.
        tokens["bob"] = manage("issue_token", "bob")

        def check_discovery(project, oid):
            password = secrets.token_urlsafe(24)
            manage("create_user", "casey", "--password-stdin", stdin=password + "\n")
            manage("grant", "alice/relay", "casey", "writer")
            run(
                "node",
                ROOT / "tests/browser_discovery.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "rid": rid,
                        "project": project,
                        "push": {
                            "source": str(source),
                            "remote": restored["clone_url"],
                            "ask": ask,
                            "token": tokens["alice"],
                        },
                        "oid": oid,
                        "password": password,
                        "screenshots": str(screenshots) if screenshots else None,
                    }
                ),
                timeout=60,
            )
            manage("revoke", "alice/relay-core", "casey")
            cards = cli("project", "show", rid, project)["items"]
            assert [(card["kind"], card["column"]) for card in cards] == [
                ("pull", "active"),
                ("issue", "done"),
            ]
            print(
                "Mobile alias, profile, symbol return and web-to-CLI board move passed."
            )

        pending = exercise_discovery(
            restored,
            cli,
            git,
            guest_git,
            manage,
            first,
            number,
            source,
            large_fork,
            check_discovery if browser else None,
        )
    if pending:
        with server(env) as url:
            after_restart(cli, rid, pending)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--landing", action="store_true", help="run the merge installation separately"
    )
    mode.add_argument(
        "--automation", action="store_true", help="exercise workflow admission"
    )
    mode.add_argument(
        "--integrations", action="store_true", help="exercise contribution moderation"
    )
    mode.add_argument(
        "--advice",
        action="store_true",
        help="exercise review handoff without a provider",
    )
    mode.add_argument(
        "--tooling",
        action="store_true",
        help="exercise accounts, scripting and Git shortcuts",
    )
    mode.add_argument(
        "--community", action="store_true", help="exercise discussions and fork PRs"
    )
    mode.add_argument(
        "--personal", action="store_true", help="exercise personal repository discovery"
    )
    parser.add_argument(
        "--runner",
        action="store_true",
        help="opt in to real isolated jobs with --automation",
    )
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument(
        "--large-fork", action="store_true", help="exercise the 64 MiB fork boundary"
    )
    args = parser.parse_args()
    if args.runner and not args.automation:
        parser.error("--runner requires --automation")
    if not PYTHON.is_file():
        parser.error("Install the backend dependencies first")
    with tempfile.TemporaryDirectory(prefix="git-accept-") as temp:
        exercise(
            Path(temp),
            args.browser,
            args.screenshots,
            args.large_fork,
            landing=args.landing,
            automation=args.automation,
            integrations=args.integrations,
            advice=args.advice,
            tooling=args.tooling,
            personal=args.personal,
            community=args.community,
            runner=args.runner,
        )
