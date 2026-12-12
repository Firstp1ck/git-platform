"""Cross-client checks for discussion files and Git-linked publications."""

import json
import os
import secrets
import tempfile
from pathlib import Path

from acceptance import BACKEND, MANAGE, PYTHON, ROOT, git_askpass, run, server


def create_sources(folder, remote, env):
    work = folder / "source"
    run("git", "init", "-b", "main", work, env=env)

    def local(*args):
        return run("git", *args, env=env, cwd=work)

    local("config", "user.name", "Alice")
    local("config", "user.email", "alice@example.invalid")
    local("remote", "add", "origin", remote)
    note = work / "notes.txt"
    note.write_text("published\n")
    local("add", "notes.txt")
    local("commit", "-m", "Published source")
    original = local("rev-parse", "HEAD")
    local("tag", "lightweight")
    local("tag", "file", "HEAD:notes.txt")
    local("tag", "directory", "HEAD^{tree}")
    local("tag", "-a", "inner", "-m", "Annotated")
    local(
        "-c",
        "advice.nestedTag=false",
        "tag",
        "-a",
        "build/v1",
        "-m",
        "Nested",
        "refs/tags/inner",
    )
    raw = local("rev-parse", "refs/tags/build/v1")
    assert raw != original == local("rev-parse", raw + "^{}")
    local("switch", "-c", "build/v1")
    note.write_text("not the published file\n")
    local("commit", "-am", "Move only the branch")
    newer = local("rev-parse", "HEAD")
    local("push", "origin", "refs/heads/main", "refs/heads/build/v1", "--tags")
    refs = dict(
        reversed(row.split("\t")) for row in local("ls-remote", "origin").splitlines()
    )
    assert refs["refs/tags/build/v1"] == raw
    assert refs["refs/tags/build/v1^{}"] == original
    assert refs["refs/heads/build/v1"] == newer != original
    return original, raw, newer


def exercise(folder):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(folder / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    manage("migrate", "--noinput")
    passwords = {name: secrets.token_urlsafe() for name in ("alice", "bob", "mallory")}
    tokens = {}
    for name, password in passwords.items():
        manage("create_user", name, "--password-stdin", stdin=password + "\n")
        tokens[name] = manage("issue_token", name)
    with server(env) as url:

        def cli(*args, actor="alice", credential=None, error=None):
            out = run(
                PYTHON,
                ROOT / "cli/gp.py",
                "--json",
                *args,
                timeout=75,
                env=dict(
                    env,
                    GIT_PLATFORM_URL=url,
                    GIT_PLATFORM_TOKEN=credential or tokens[actor],
                ),
                denied=error is not None,
            )
            if error:
                code = json.loads(out.splitlines()[-1])["code"]
                assert code == error, (args[:2], code, error)
                return
            return json.loads(out)

        repo = cli("repo", "create", "relay")
        rid = str(repo["id"])
        manage("grant", "alice/relay", "bob", "reader")
        author = dict(
            env,
            GIT_ASKPASS=git_askpass(folder),
            TEST_ACTOR="alice",
            GIT_PLATFORM_TOKEN=tokens["alice"],
        )
        original, raw, newer = create_sources(folder, repo["clone_url"], author)
        bare = folder / "data" / "repos" / f"{rid}.git"
        run("git", "pack-refs", "--all", cwd=bare, env=env)
        assert run("git", "rev-parse", "refs/tags/build/v1", cwd=bare, env=env) == raw
        assert cli("branches", rid, actor="bob")["items"] == [
            {"name": "build/v1", "oid": newer},
            {"name": "main", "oid": original},
        ]
        cli("issue", "create", rid, "--title", "Check the recording")
        cli(
            "pr",
            "create",
            rid,
            "--title",
            "Update notes",
            "--head",
            "build/v1",
            "--base",
            "main",
        )
        print(
            "Real Git pushed nested tags, noncommit objects and a different branch at the same name."
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gp-distribution-") as temp:
        exercise(Path(temp))
