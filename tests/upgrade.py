"""Exercise migration of an installation containing the original review schema."""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from acceptance import BACKEND, MANAGE, ROOT, run, server
from identity import legacy_access
from integrations import configure_destination


def seed_large_access_lists(db):
    # Original installations had no grant or token caps. Keep one extra
    # row beyond the new limit so dropping the oldest or newest is visible.
    db.executemany(
        """INSERT INTO auth_user
        (id,username,password,is_superuser,first_name,last_name,email,
         is_staff,is_active,date_joined)
        VALUES(?,?,'!',0,'','','',0,1,CURRENT_TIMESTAMP)""",
        ((i + 3, f"legacy-{i:04d}") for i in range(1000)),
    )
    db.execute(
        """INSERT INTO hosting_grant(repo_id,user_id,role)
        SELECT 1,id,'writer' FROM auth_user WHERE username LIKE 'legacy-%'"""
    )
    db.executemany(
        "INSERT INTO hosting_token(user_id,digest) VALUES(1,?)",
        (
            (hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),)
            for _ in range(999)
        ),
    )
    owner_last = secrets.token_urlsafe(32)
    writer_last = secrets.token_urlsafe(32)
    for user_id, value in ((1, owner_last), (1002, writer_last)):
        db.execute(
            "INSERT INTO hosting_token(user_id,digest) VALUES(?,?)",
            (user_id, hashlib.sha256(value.encode()).hexdigest()),
        )
    return owner_last, writer_last


def triggers(db):
    return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"))


def seed_collaboration(db):
    # Give all six kinds identical timestamps and no inbox rows. Activity
    # must be reconstructed from authorship even without any recipients.
    db.execute(
        "UPDATE hosting_comment SET created_at=(SELECT created_at FROM hosting_pull)"
    )
    db.execute(
        """INSERT INTO hosting_issue
        (id,repo_id,number,title,author_id,body,created_at,state)
        SELECT 1,1,1,'Old issue',2,'',created_at,'open' FROM hosting_pull"""
    )
    db.execute(
        """INSERT INTO hosting_issuecomment (issue_id,author_id,body,created_at)
        SELECT 1,1,'Issue response',created_at FROM hosting_pull"""
    )
    db.execute(
        """INSERT INTO hosting_reviewthread
        (id,pull_id,author_id,body,created_at,base_oid,head_oid,merge_base_oid,
         path,side,line,excerpt,state)
        SELECT 1,1,2,'Old thread',created_at,base_oid,head_oid,base_oid,
               'notes','old',1,'main','open' FROM hosting_comment"""
    )
    db.execute(
        """INSERT INTO hosting_reply (thread_id,author_id,body,created_at)
        SELECT 1,1,'Old reply',created_at FROM hosting_pull"""
    )
    assert db.execute("SELECT COUNT(*) FROM hosting_notice").fetchone() == (0,)


def schema(data):
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return (
            db.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall(),
            db.execute(
                "SELECT app,name FROM django_migrations ORDER BY app,name"
            ).fetchall(),
        )


def refused_downgrade(data, env, target, reason):
    before = schema(data)
    error = run(
        *MANAGE,
        "migrate",
        "hosting",
        target,
        "--noinput",
        env=env,
        cwd=BACKEND,
        denied=True,
    )
    assert reason in error, error[-500:]
    assert schema(data) == before


def discovery_backup(root, data, backend, env, git, head):
    before = shutil.copytree(data, root / "before-landing")
    bare = before / "repos/1.git"
    git("-C", bare, "update-ref", "refs/git-platform/merges/1/result", head)
    git("-C", bare, "update-ref", "-d", "refs/heads/topic", head)
    git("-C", bare, "pack-refs", "--all", "--prune")
    run(
        sys.executable,
        backend / "manage.py",
        "shell",
        "-c",
        """
from hosting.models import Card, Project, Pull
pull = Pull.objects.get()
board = Project.objects.create(repo=pull.repo, name="Release review")
Card.objects.create(project=board, pull=pull, column="active")
""",
        cwd=backend,
        env=dict(env, GIT_PLATFORM_DATA=str(before)),
    )
    return before


def restore_discovery(root, before, backend, env, git, token, head):
    restored = shutil.copytree(before, root / "restored-discovery")
    bare = restored / "repos/1.git"
    assert git("-C", bare, "rev-parse", "refs/git-platform/merges/1/result") == head
    run(
        sys.executable,
        backend / "manage.py",
        "shell",
        "-c",
        """
from django.test import Client
from hosting.browse import refs
from hosting.models import Comment, Repository
repo = Repository.objects.get()
assert refs(repo) == {"main": Comment.objects.get().base_oid}
client = Client(HTTP_HOST="127.0.0.1", HTTP_AUTHORIZATION="Bearer " + input())
root = "/api/v1/repos/1"
pull = client.get(root + "/pulls/1").json()
assert pull["head"] == "topic" and pull["comments"][0]["body"] == "Original review"
assert client.get(root + "/pulls/1/files").json()["code"] == "comparison_unavailable"
board = client.get(root + "/projects/1").json()
assert board["name"] == "Release review"
assert board["items"] == [dict(kind="pull", number=1, title="Old pull", state="open", column="active")]
""",
        stdin=token + "\n",
        cwd=backend,
        env=dict(env, GIT_PLATFORM_DATA=str(restored)),
    )
    print(
        "Discovery backup retained a packed ref, project and review after branch deletion."
    )


def upgrade_discovery(root, before, backend, env, git, token, head):
    # Keep the real backup unchanged for the subsequent old-release restore.
    copy = shutil.copytree(before, root / "upgrade-discovery")
    isolated = dict(env, GIT_PLATFORM_DATA=str(copy))
    bare = copy / "repos/1.git"
    ref = "refs/git-platform/merges/1/result"
    original = schema(copy)
    failure = run(
        *MANAGE, "migrate", "--noinput", env=isolated, cwd=BACKEND, denied=True
    )
    assert "1" in failure and "git-platform" in failure, failure
    assert schema(copy) == original
    assert git("-C", bare, "rev-parse", ref) == head

    def cli(program, url, *args):
        return json.loads(
            run(
                sys.executable,
                program,
                "--json",
                *args,
                env=dict(isolated, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token),
            )
        )

    with server(isolated, backend=backend) as url:
        new = ROOT / "cli/gp.py"
        assert cli(new, url, "project", "show", "1", "1")["items"][0]["state"] == "open"
        assert "state" not in cli(new, url, "pr", "show", "1", "1")
    git("-C", bare, "update-ref", "-d", ref, head)
    for version in ("0007", "0006"):
        run(
            *MANAGE,
            "migrate",
            "hosting",
            version,
            "--noinput",
            env=isolated,
            cwd=BACKEND,
        )
        if version == "0006":
            assert schema(copy) == original

    run(*MANAGE, "migrate", "--noinput", env=isolated, cwd=BACKEND)
    with server(isolated) as url:
        old = backend.parent / "cli/gp.py"
        assert (
            cli(old, url, "pr", "show", "1", "1")["comments"][0]["body"]
            == "Original review"
        )
        summary = cli(new, url, "pr", "review", "1", "1")
        assert summary["generation"] == 1 and summary["state"] == "open"
        assert summary["revision"] is None and summary["blockers"] == [
            "comparison_unavailable"
        ]
        cli(new, url, "pr", "close", "1", "1", "--generation", "1")
        assert (
            cli(new, url, "project", "show", "1", "1")["items"][0]["state"] == "closed"
        )
        assert cli(old, url, "project", "show", "1", "1")["items"][0]["state"] == "open"
    run(*MANAGE, "migrate", "hosting", "0007", "--noinput", env=isolated, cwd=BACKEND)
    refused_downgrade(copy, isolated, "0006", "Removing landing would discard")
    print(
        "Packed collision refused, clean reversal passed and both CLI generations read the deleted-branch PR."
    )


def landing_upgrade(root, data, backend, env, git, token, base, head):
    before = shutil.copytree(data, root / "before-distribution")
    isolated = dict(env, GIT_PLATFORM_DATA=str(before), GIT_PLATFORM_TOKEN=token)
    old = backend.parent / "cli/gp.py"
    new = ROOT / "cli/gp.py"
    run(
        sys.executable,
        backend / "manage.py",
        "migrate",
        "--noinput",
        env=isolated,
        cwd=backend,
    )

    def cli(program, url, *args):
        return json.loads(
            run(
                sys.executable,
                program,
                "--json",
                *args,
                env=dict(isolated, GIT_PLATFORM_URL=url),
            )
        )

    key = str(uuid4())
    args = (
        "pr",
        "merge",
        "1",
        "1",
        "--generation",
        "1",
        "--method",
        "squash",
        "--base-oid",
        base,
        "--head-oid",
        head,
        "--request-id",
        key,
    )
    with server(isolated, backend=backend) as url:
        assert cli(new, url, "pr", "review", "1", "1")["state"] == "open"
        receipt = cli(old, url, *args)
        attempt = ("merge", "show", "1", str(receipt["id"]))
        result = cli(old, url, *attempt)
        assert result["status"] == "merged" and result["result"]["verified"]
        assert result["result"]["parents"] == [base]
    git("-C", before / "repos/1.git", "update-ref", "-d", "refs/heads/topic", head)
    for target, version in (("upgrade", BACKEND), ("restore", backend)):
        copy = shutil.copytree(before, root / (target + "-landing"))
        isolated["GIT_PLATFORM_DATA"] = str(copy)
        if target == "upgrade":
            run(*MANAGE, "migrate", "--noinput", env=isolated, cwd=version)
        schema(copy)
        bare = copy / "repos/1.git"
        assert (
            git("-C", bare, "rev-parse", "refs/heads/main") == result["result"]["oid"]
        )
        assert (
            git(
                "-C",
                bare,
                "rev-parse",
                f"refs/git-platform/merges/{receipt['id']}/source",
            )
            == head
        )
        with server(isolated, backend=version) as url:
            for client in (old, new):
                assert cli(client, url, *attempt) == result
                assert cli(client, url, *args) == receipt
                assert cli(client, url, "pr", "show", "1", "1")["state"] == "merged"
    print(
        "Upgrade and offline restore preserved a squash, its removed source, credential and receipt."
    )


def distribution_upgrade(root, data, backend, env, token, base):
    before = shutil.copytree(data, root / "before-automation")
    isolated = dict(env, GIT_PLATFORM_DATA=str(before), GIT_PLATFORM_TOKEN=token)
    old = backend.parent / "cli/gp.py"
    new = ROOT / "cli/gp.py"
    run(
        sys.executable,
        backend / "manage.py",
        "migrate",
        "--noinput",
        env=isolated,
        cwd=backend,
    )

    def cli(program, url, *args):
        return json.loads(
            run(
                sys.executable,
                program,
                "--json",
                *args,
                env=dict(isolated, GIT_PLATFORM_URL=url),
            )
        )

    payload = b"package at the distribution boundary\x00\xff"
    artifact = root / "upgrade.bin"
    artifact.write_bytes(payload)
    publish = (
        "package",
        "publish",
        "1",
        "relay",
        "1.0",
        str(artifact),
        "--kind",
        "branch",
        "--ref",
        "main",
        "--oid",
        base,
        "--visibility",
        "private",
        "--request-id",
        str(uuid4()),
        "--sha256",
        hashlib.sha256(payload).hexdigest(),
    )
    resolve = ("package", "resolve", "1", "relay", "1.0")
    with server(isolated, backend=backend) as url:
        receipt = cli(old, url, *publish)
        package = cli(old, url, *resolve)
        assert package["id"] == receipt["id"] and package["source"]["commit"] == base
        for args in (
            ("workflow", "list", "1"),
            ("run", "list", "1"),
            ("workflow", "requirements", "1", "--branch", "main"),
            ("pr", "runner-checks", "1", "1"),
            ("auth", "dispatch-tokens"),
        ):
            message = run(
                sys.executable,
                new,
                *args,
                env=dict(isolated, GIT_PLATFORM_URL=url),
                denied=True,
            )
            assert "This server may not support automation." in message, args
        assert cli(new, url, "policy", "show", "1", "--branch", "main")["version"] == 0
        assert cli(new, url, "auth", "tokens")["items"]
        print("The new CLI distinguished missing automation routes from access loss.")
    for target, version in (("upgrade", BACKEND), ("restore", backend)):
        copy = shutil.copytree(before, root / (target + "-distribution"))
        isolated["GIT_PLATFORM_DATA"] = str(copy)
        if target == "upgrade":
            run(*MANAGE, "migrate", "--noinput", env=isolated, cwd=version)
        schema(copy)
        with server(isolated, backend=version) as url:
            for index, client in enumerate((old, new)):
                assert cli(client, url, *publish) == receipt
                assert cli(client, url, *resolve) == package
                output = root / f"{target}-{index}.bin"
                download = (
                    "package",
                    "download",
                    "1",
                    str(receipt["id"]),
                    "--output",
                    str(output),
                )
                assert cli(client, url, *download) == package["file"]
                assert output.read_bytes() == payload
    print(
        "Upgrade and offline restore retained the package, source, bytes and receipt."
    )


def tooling_compatibility(root, data, env, previous, token):
    # Keep a separate installation for the two server versions so neither
    # writes to the upgrade test's original data directory.
    copy = shutil.copytree(data, root / "before-tooling")
    old = previous.parent / "cli/gp.py"
    new = ROOT / "cli/gp.py"
    isolated = dict(env, GIT_PLATFORM_DATA=str(copy), GIT_PLATFORM_TOKEN=token)
    run(
        sys.executable,
        previous / "manage.py",
        "migrate",
        "--noinput",
        env=isolated,
        cwd=previous,
    )

    def cli(program, *args, missing=False):
        result = run(
            sys.executable,
            program,
            "--json",
            *args,
            cwd=root,
            env=dict(isolated, GIT_PLATFORM_URL=url),
            denied=missing,
        )
        if missing:
            error = json.loads(result.splitlines()[-1])
            assert error.get("status") == 404 and error["code"] == "not_found", (
                args[:2],
                error["code"],
            )
            return
        return json.loads(result)

    commands = (("repo", "list"), ("issue", "list", "1"), ("pr", "list", "1"))
    with server(isolated, backend=previous) as url:
        for command in commands:
            assert cli(old, *command) == cli(new, *command)
        cli(new, "schema", missing=True)
        cli(new, "api", "/repos", missing=True)
        isolated["GIT_PLATFORM_TOKEN_WORK"] = token
        cli(
            new,
            "account",
            "add",
            "WORK",
            "--user",
            "alice",
            "--origin",
            url,
            missing=True,
        )
        assert not (root / ".config/git-platform/accounts.json").exists()
        assert cli(new, "repo", "show", "1")["owner"] == "alice"
    run(*MANAGE, "migrate", "--noinput", env=isolated, cwd=BACKEND)
    with server(isolated) as url:
        for command in commands:
            assert cli(old, *command) == cli(new, *command)
        for path, field, value in (
            ("/repos", "name", "relay"),
            ("/repos/1/issues", "title", "Old issue"),
            ("/repos/1/pulls", "title", "Old pull"),
        ):
            assert cli(new, "api", path, "--fields", field) == {
                "items": [{field: value}],
                "next": None,
            }
    print("Both clients read all three lists before and after the catalog upgrade.")


def personal_upgrade(root, data, env, previous, token, base, password=None):
    copy = shutil.copytree(data, root / "before-personal")
    old = previous.parent / "cli/gp.py"
    new = ROOT / "cli/gp.py"
    isolated = dict(env, GIT_PLATFORM_DATA=str(copy), GIT_PLATFORM_TOKEN=token)

    def cli(program, *args, missing=False):
        result = run(
            sys.executable,
            program,
            "--json",
            *args,
            cwd=root,
            env=dict(isolated, GIT_PLATFORM_URL=url),
            denied=missing,
        )
        if missing:
            error = json.loads(result.splitlines()[-1])
            assert error.get("status") == 404 and error["code"] == "not_found"
            return
        return json.loads(result)

    def manage(*args):
        return run(*MANAGE, *args, cwd=BACKEND, env=isolated)

    run(
        sys.executable,
        previous / "manage.py",
        "migrate",
        "--noinput",
        env=isolated,
        cwd=previous,
    )
    with server(isolated, backend=previous) as url:
        cli(old, "repo", "visibility", "1", "public", "--confirm", "alice/relay")
        cli(old, "repo", "star", "1")
        for args in (
            ("repo", "list"),
            ("starred",),
            ("profile", "show", "alice"),
            ("schema",),
            ("api", "/repos", "--fields", "name"),
        ):
            assert cli(old, *args) == cli(new, *args)
        if password:
            run(
                "node",
                ROOT / "tests/browser_legacy_library.mjs",
                stdin=json.dumps({"url": url, "password": password}),
                env=os.environ,
                timeout=60,
            )
        for args in (
            ("library", "stars", "--q", "relay"),
            ("library", "repos", "--sort", "name"),
            ("recent",),
            ("feed",),
            ("profile", "pins", "alice"),
            ("pins", "show"),
            ("pins", "set", "--version", "0", "--ids", "1", "--confirm-public"),
            ("overview", "1", "--ref", "main"),
        ):
            cli(new, *args, missing=True)

    # The six legacy contributions share one instant. Reply wins the tie.
    original = schema(copy)
    manage("migrate", "--noinput")
    manage("migrate", "hosting", "0011", "--noinput")
    assert schema(copy) == original
    manage("migrate", "--noinput")
    with server(isolated) as url:
        assert cli(old, "api", "/repos", "--fields", "name")["items"] == [
            {"name": "relay"}
        ]
        assert cli(old, "starred") == cli(new, "starred")
        (row,) = cli(new, "library", "stars")["items"]
        assert row["change"]["kind"] == "reply" and row["languages"] is None
        assert cli(new, "overview", "1", "--ref", "main")["oid"] == base

    manage("refresh_discovery", "--all")
    attempt = (
        "pins",
        "set",
        "--version",
        "0",
        "--ids",
        "1",
        "--confirm-public",
        "--request-id",
        str(uuid4()),
    )
    with server(isolated) as url:
        (indexed,) = cli(new, "recent")["items"]
        assert indexed["languages"] == [] and indexed["change"] == row["change"]
        assert cli(new, *attempt) == {"ok": True}
    backup = shutil.copytree(copy, root / "restored-personal")
    # Exercise the pin guard alone. Django commits each reversal separately.
    manage("migrate", "hosting", "0012", "--noinput")
    refused_downgrade(
        copy, isolated, "0011", "Removing personal discovery would discard"
    )
    manage("migrate", "--noinput")
    isolated["GIT_PLATFORM_DATA"] = str(backup)
    manage("refresh_discovery", "1")
    with server(isolated) as url:
        assert cli(new, *attempt) == {"ok": True}
        assert cli(new, "pins", "show")["version"] == 1
        (pin,) = cli(new, "--anonymous", "profile", "pins", "alice")["items"]
        assert pin["id"] == 1 and pin["role"] == "visitor"
        assert cli(new, "recent")["items"][0]["change"] == row["change"]
    assert schema(backup) == schema(copy)
    print(
        "Library, last change and public pins survived upgrade, refresh and offline restore."
    )


def community_upgrade(
    root, data, env, previous, owner, contributor, git, head, password
):
    before = shutil.copytree(data, root / "before-community")
    old, new = previous.parent / "cli/gp.py", ROOT / "cli/gp.py"
    isolated = dict(env, GIT_PLATFORM_DATA=str(before))

    def cli(*args, program=new, token=owner, denied=False):
        value = run(
            sys.executable,
            program,
            "--json",
            *args,
            cwd=root,
            env=dict(isolated, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token),
            denied=denied,
        )
        return json.loads(value.splitlines()[-1] if denied else value)

    def manage(*args):
        return run(*MANAGE, *args, env=isolated, cwd=BACKEND)

    run(
        sys.executable,
        previous / "manage.py",
        "migrate",
        "--noinput",
        env=isolated,
        cwd=previous,
    )
    with server(isolated, backend=previous) as url:
        cli(
            "repo", "visibility", "1", "public", "--confirm", "alice/relay", program=old
        )
        fork = cli("repo", "fork", "1", "visitor-copy", program=old, token=contributor)
        historical = cli("pr", "show", "1", "1", program=old)
        assert cli("pr", "show", "1", "1") == historical
        assert cli("discussion", "list", "1", denied=True)["code"] == "not_found"
        if password:
            run(
                "node",
                ROOT / "tests/browser_community.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "password": password,
                        "rid": "1",
                        "number": "1",
                        "legacy": True,
                    }
                ),
                timeout=60,
            )
    original = schema(before)
    copy = shutil.copytree(before, root / "upgrade-community")
    isolated["GIT_PLATFORM_DATA"] = str(copy)
    bare = copy / "repos/1.git"
    collision = "refs/git-platform/proposals/2/1"
    git("-C", bare, "update-ref", collision, head)
    git("-C", bare, "pack-refs", "--all")
    error = run(*MANAGE, "migrate", "--noinput", env=isolated, cwd=BACKEND, denied=True)
    assert "propos" in error.lower() and schema(copy) == original
    git("-C", bare, "update-ref", "-d", collision, head)
    manage("migrate", "--noinput")
    manage("migrate", "hosting", "0012", "--noinput")
    assert schema(copy) == original
    manage("migrate", "--noinput")
    with server(isolated) as url:
        assert cli("pr", "show", "1", "1", program=old) == historical
        assert cli("pr", "show", "1", "1") == historical
        cli("community", "set", "1", "--outside", "true", "--version", "0")
        branch = ["--source", str(fork["id"]), "--base", "main", "--head", "topic"]
        preview = cli("pr", "preview-fork", "1", *branch, token=contributor)
        assert preview["head_oid"] == head
        version = str(preview["visibility_version"])
        topic = cli(
            "discussion",
            "create",
            "1",
            "--category",
            "general",
            "--title",
            "Help",
            "--body",
            "Where are the docs?",
            "--visibility-version",
            version,
            token=contributor,
        )
        publish = [
            "pr",
            "create-fork",
            "1",
            "--title",
            "From a fork",
            "--body",
            "",
            *branch,
            "--base-oid",
            preview["base_oid"],
            "--head-oid",
            head,
            "--visibility-version",
            version,
            "--upstream-name",
            preview["upstream_name"],
            "--source-visibility-version",
            str(preview["source_visibility_version"]),
            "--confirm-publish-history",
            "--request-id",
            str(uuid4()),
        ]
        saved = cli(*publish, token=contributor)
        assert saved["number"] == 2
        assert cli("pr", "show", "1", "2", program=old)["head"] == "bob:topic"
        destination = root / "wrong-branch"
        cli("pr", "checkout", "1", "2", str(destination), program=old, denied=True)
        assert not destination.exists()
    restored = shutil.copytree(copy, root / "restored-community")
    # Isolate the community guard from a valid reversal of empty space tables.
    manage("migrate", "hosting", "0013", "--noinput")
    refused_downgrade(copy, isolated, "0012", "IrreversibleError")
    manage("migrate", "--noinput")
    isolated["GIT_PLATFORM_DATA"] = str(restored)
    manage("reconcile_proposals", "1")
    assert schema(restored) == schema(copy)
    assert git("-C", restored / "repos/1.git", "rev-parse", collision) == head
    with server(isolated) as url:
        assert cli(*publish, token=contributor) == saved
        assert cli("discussion", "show", "1", str(topic["number"]))["author"] == "bob"
        assert cli("pr", "show", "1", "2")["fork"]["ready"]
    isolated["GIT_PLATFORM_DATA"] = str(before)
    with server(isolated, backend=previous) as url:
        assert cli("pr", "show", "1", "1", program=old) == historical
    print(
        "Personal discovery upgrade, legacy checkout refusal and community restore passed."
    )


def upgrade(
    root,
    previous_backend=None,
    identity_backend=None,
    discovery_backend=None,
    landing_backend=None,
    distribution_backend=None,
    automation_backend=None,
    integrations_backend=None,
    advice_backend=None,
    tooling_backend=None,
    personal_backend=None,
    *,
    browser=False,
):
    if browser and not tooling_backend:
        raise ValueError(
            "--browser requires the tooling baseline from scripts/check-restore.sh"
        )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_PLATFORM_DATA": str(root / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    # The historical migration sequence starts in the original storage layout.
    data = root / "data"
    data.mkdir(mode=0o700)
    (data / "platform.sqlite3").touch(mode=0o600)
    manage("migrate", "auth", "--noinput")
    manage("migrate", "sessions", "--noinput")
    manage("migrate", "hosting", "0001", "--noinput")
    old_password = secrets.token_urlsafe()
    owner_password = secrets.token_urlsafe()
    for user in ("alice", "bob"):
        manage(
            "create_user",
            user,
            "--password-stdin",
            stdin=(old_password if user == "bob" else owner_password) + "\n",
        )
    token = secrets.token_urlsafe(32)
    owner_token = secrets.token_urlsafe(32)
    bare = data / "repos/1.git"
    work = root / "work"

    def git(*args):
        return run(
            "git",
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=alice@example.invalid",
            *args,
            cwd=root,
            env=env,
        )

    git("init", "--bare", "--initial-branch=main", bare)
    git("init", "--initial-branch=main", work)
    for branch in ("main", "topic"):
        if branch == "topic":
            git("-C", work, "switch", "-c", branch)
        (work / "notes").write_text(branch + "\n")
        git("-C", work, "add", "notes")
        git("-C", work, "commit", "-m", branch)
        git("-C", work, "push", bare, branch)
    base, head = (git("-C", bare, "rev-parse", branch) for branch in ("main", "topic"))
    key = uuid4()
    # Insert through the original column set so new model defaults cannot
    # mask a migration that loses a relationship or changes an existing ID.
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for user_id, value in enumerate((owner_token, token), start=1):
            db.execute(
                "INSERT INTO hosting_token(user_id,digest) VALUES(?,?)",
                (user_id, hashlib.sha256(value.encode()).hexdigest()),
            )
        db.execute(
            "INSERT INTO hosting_repository(id,owner_id,name,ready) VALUES(1,1,'relay',1)"
        )
        db.execute(
            "INSERT INTO hosting_grant(repo_id,user_id,role) VALUES(1,2,'reader')"
        )
        owner_last, writer_last = seed_large_access_lists(db)
        db.execute(
            """INSERT INTO hosting_pull
            (id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
            VALUES (1,1,1,'Old pull',1,'','main','topic',CURRENT_TIMESTAMP,?)""",
            (uuid4().hex,),
        )
        db.execute(
            """INSERT INTO hosting_comment
            (id,pull_id,author_id,body,base_oid,head_oid,created_at,request_id)
            VALUES (1,1,2,'Original review',?,?,CURRENT_TIMESTAMP,?)""",
            (base, head, key.hex),
        )
    if previous_backend:
        shutil.copytree(data, root / "before")
    manage("migrate", "hosting", "0005", "--noinput")
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        seed_collaboration(db)
        guards = triggers(db)
        assert len(guards) == 12
    if identity_backend:
        shutil.copytree(data, root / "before-discovery")
    manage("migrate", "hosting", "0006", "--noinput")
    manage("migrate", "hosting", "0005", "--noinput")
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db:
        assert triggers(db) == guards
    if discovery_backend:
        manage("migrate", "hosting", "0006", "--noinput")
        before_landing = discovery_backup(root, data, discovery_backend, env, git, head)
    if landing_backend:
        landing_upgrade(root, data, landing_backend, env, git, owner_last, base, head)
    if distribution_backend:
        distribution_upgrade(root, data, distribution_backend, env, owner_last, base)
    if advice_backend:
        tooling_compatibility(root, data, env, advice_backend, owner_last)
    if tooling_backend:
        personal_upgrade(
            root,
            data,
            env,
            tooling_backend,
            owner_last,
            base,
            owner_password if browser else None,
        )
    if personal_backend:
        community_upgrade(
            root,
            data,
            env,
            personal_backend,
            owner_last,
            token,
            git,
            head,
            owner_password if browser else None,
        )
    manage("migrate", "--noinput")
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db:
        assert guards.items() <= triggers(db).items()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute(
            "SELECT COUNT(*) FROM hosting_token WHERE user_id=1"
        ).fetchone() == (1001,)
        assert db.execute(
            "SELECT COUNT(*) FROM hosting_grant WHERE repo_id=1"
        ).fetchone() == (1001,)
    http = build_opener(ProxyHandler({}))
    with server(env) as url:

        def api(path, payload=None, *, credential=token):
            req = Request(
                url
                + "/api/v1"
                + (
                    ""
                    if path.startswith(("/notifications", "/activity", "/resolve/"))
                    else "/repos/1"
                )
                + path,
                headers={
                    "Authorization": "Bearer " + credential,
                    "Content-Type": "application/json",
                },
                data=json.dumps(payload).encode() if payload else None,
            )
            with http.open(req, timeout=8) as response:
                return json.load(response)

        assert api("")["role"] == "reader"
        assert api("", credential=owner_token)["role"] == "owner"
        assert api("", credential=owner_last)["role"] == "owner"
        assert api("", credential=writer_last)["role"] == "writer"
        print("Upgrade retained 1,001 direct grants and 1,001 owner tokens.")
        detail = api("/pulls/1")
        assert detail["title"] == "Old pull" and len(detail["comments"]) == 1
        saved = detail["comments"][0]
        assert saved["body"] == "Original review" and saved["author"] == "bob"
        assert saved["base_oid"] == base and saved["head_oid"] == head
        assert api("/pulls/1/files")["files"] == ["notes"]
        assert (
            api(
                "/pulls/1/comments",
                {
                    "body": saved["body"],
                    "base_oid": base,
                    "head_oid": head,
                    "request_id": str(key),
                },
            )
            == saved
        )
        assert api("/pulls/1")["comments"] == [saved]
        inbox = "/notifications?state=inbox"
        assert api(inbox, credential=owner_token) == {"items": [], "next": None}
        history = api("/activity")["items"]
        assert [(row["kind"], row["actor"]) for row in history] == [
            ("reply", "alice"),
            ("thread", "bob"),
            ("comment", "bob"),
            ("pull", "alice"),
            ("issue_comment", "alice"),
            ("issue", "bob"),
        ]
        assert len({row["created_at"] for row in history}) == 1
        issue = api(
            "/issues", {"title": "Upgrade", "body": "", "request_id": str(uuid4())}
        )
        new, original = api("/issues")["items"]
        assert new == issue and original["title"] == "Old issue"
        assert api("/issues/1")["comments"][0]["body"] == "Issue response"
        thread = api(
            "/pulls/1/threads",
            {
                "path": "notes",
                "side": "new",
                "line": "1",
                "base_oid": base,
                "head_oid": head,
                "body": "Verify the change",
                "request_id": str(uuid4()),
            },
        )
        assert thread["excerpt"] == "topic"
        old, new = api("/pulls/1/threads")["items"]
        assert new == thread and old["excerpt"] == "main"
        assert old["replies"][0]["body"] == "Old reply"
        notices = api(inbox, credential=owner_token)["items"]
        assert [item["kind"] for item in notices] == ["thread", "issue"]
        latest = api("/activity")["items"]
        assert [row["kind"] for row in latest[:2]] == ["thread", "issue"]
        assert latest[2:] == history
        print(
            "All six tied contribution kinds survived clean reversal and reapplication."
        )
        api(
            "/rename",
            {"name": "relay-next", "request_id": str(uuid4())},
            credential=owner_token,
        )
        legacy_access(url, owner_password)
        api(
            "/pulls/1/state",
            {"request_id": str(uuid4()), "generation": "1", "state": "closed"},
            credential=owner_last,
        )
        assert api("/pulls/1/review")["state"] == "closed"
        if previous_backend:
            manage("revoke_token", "bob")
            try:
                api("")
            except HTTPError as error:
                with error:
                    assert error.code == 401
            else:
                raise AssertionError(
                    "The upgraded installation still accepts a revoked token"
                )

    # Django commits each reverse migration independently. Exercise each
    # guard at its own boundary before storing data for later versions.
    current = schema(data)
    manage("migrate", "hosting", "0007", "--noinput")
    refused_downgrade(data, env, "0005", "Removing landing would discard")
    manage("migrate", "--noinput")
    assert schema(data) == current
    git("-C", bare, "update-ref", "refs/tags/v1", base)
    publication = {
        "tag": "v1",
        "oid": base,
        "visibility": "private",
        "title": "Upgrade build",
        "notes": "Check rollback.",
        "request_id": str(uuid4()),
    }
    with server(env) as url:
        receipt = api("/releases", publication, credential=owner_last)
    manage("migrate", "hosting", "0008", "--noinput")
    refused_downgrade(data, env, "0007", "Removing distribution would discard")
    manage("migrate", "--noinput")
    assert schema(data) == current
    with server(env) as url:
        assert api("/releases", publication, credential=owner_last) == receipt
        release = api(f"/releases/{receipt['id']}", credential=owner_last)
        assert release["source"]["commit"] == base
        assert api("/pulls/1/review", credential=owner_last)["state"] == "closed"
        assert (
            api("/resolve/alice/relay", credential=owner_last)["name"] == "relay-next"
        )
        assert api("/activity", credential=owner_last)["items"] == [
            dict(row, repo="relay-next") for row in latest
        ]
        workflow = {
            "name": "verify",
            "version": "0",
            "definition": json.dumps(
                {
                    "branch": "main",
                    "triggers": ["manual"],
                    "interval": 0,
                    "steps": [
                        {"name": "check", "argv": ["/usr/bin/true"], "seconds": 5}
                    ],
                }
            ),
            "request_id": str(uuid4()),
        }
        path = "/automation/workflows"
        published = api(path, workflow, credential=owner_last)
        dispatch = {"oid": base, "request_id": str(uuid4())}
        submit = f"{path}/{published['id']}/dispatch"
    manage("migrate", "hosting", "0009", "--noinput")
    if automation_backend:
        # New dispatches record an audience that 0009 cannot preserve.
        with server(env, backend=automation_backend) as url:
            legacy_run = api(submit, dispatch, credential=owner_last)
        backup = shutil.copytree(data, root / "before-integrations")
    refused_downgrade(data, env, "0008", "Removing automation would discard")
    manage("migrate", "--noinput")
    assert schema(data) == current
    with server(env) as url:
        admitted = api(submit, dispatch, credential=owner_last)
        if automation_backend:
            assert admitted == legacy_run
    manage("reconcile_automation", "1", "--cancel-waiting")
    configure_destination(root, env)
    if integrations_backend:
        manage("migrate", "hosting", "0010", "--noinput")
    prior = integrations_backend or BACKEND
    with server(env, backend=prior) as url:
        if integrations_backend:
            older = dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=owner_last)
            client = (sys.executable, ROOT / "cli/gp.py", "--json")
            for command in (("policy", "1"), ("list", "1", "1")):
                message = run(*client, "advice", *command, env=older, denied=True)
                failure = json.loads(message.splitlines()[-1])
                assert failure["code"] == "not_found" and failure["status"] == 404
            review = run(*client, "pr", "review", "1", "1", env=older)
            assert json.loads(review)["state"] == "closed"
            hooks = run(*client, "hook", "list", "1", env=older)
            assert json.loads(hooks)["configuration"] == "ready"
        assert api(path, workflow, credential=owner_last) == published
        assert api(submit, dispatch, credential=owner_last) == admitted
        runs = api("/automation/runs", credential=owner_last)["items"]
        assert len(runs) == 1 and runs[0]["id"] == admitted["id"]
        assert runs[0]["status"] == "cancelled"

        def owner(path, payload=None):
            return api("/integrations/" + path, payload, credential=owner_last)

        settings = owner("hooks")
        assert settings["items"] == [] and settings["configuration"] == "ready"
        assert owner("deliveries") == {"items": [], "next": None}
        (target,) = settings["destinations"]
        subscription = {
            **target,
            "generation": str(target["generation"]),
            "events": "issue.opened",
            "visibility": settings["visibility"],
            "visibility_version": str(settings["visibility_version"]),
            "request_id": str(uuid4()),
        }
        subscribed = owner("hooks", subscription)
        proposal = {
            "title": "Pending proposal",
            "body": "Review after restore.",
            "tool": "formatter",
            "kind": "issue",
            "version": "0",
            "visibility": subscription["visibility"],
            "visibility_version": subscription["visibility_version"],
            "request_id": str(uuid4()),
        }
        held = owner("contributions", proposal)
        detail_path = f"contributions/{held['id']}"
        pending = owner(detail_path)
        assert pending["state"] == "pending" and pending["number"] is None
        issue = {"title": "Restore check", "body": "", "request_id": str(uuid4())}
        created = api("/issues", issue, credential=owner_last)
        (queued,) = owner("deliveries")["items"]
        assert queued["hook"] == subscribed["id"] and queued["status"] == "waiting"
        assert queued["subject_id"] == created["number"]
    # Without an archived host the current server needs its current
    # schema, including the pending receive check on workflow replay.
    if not integrations_backend:
        manage("migrate", "hosting", "0010", "--noinput")
    refused_downgrade(data, env, "0009", "Removing integrations would discard")
    if not integrations_backend:
        manage("migrate", "--noinput")
        assert schema(data) == current
    previous_schema = schema(data)
    copy = shutil.copytree(data, root / "restore-integrations")
    isolated = dict(env, GIT_PLATFORM_DATA=str(copy))
    for _ in range(2):
        run(
            sys.executable,
            prior / "manage.py",
            "disarm_deliveries",
            cwd=prior,
            env=isolated,
        )
    assert schema(copy) == previous_schema
    with server(isolated, backend=prior) as url:
        assert owner("contributions", proposal) == held
        assert owner(detail_path) == pending
        assert owner("hooks", subscription) == subscribed
        assert api("/issues", issue, credential=owner_last) == created
        assert owner("hooks")["items"] == []
        (stopped,) = owner("deliveries")["items"]
        assert stopped["delivery"] == queued["delivery"]
        assert stopped["status"] == "stopped" and stopped["attempt_count"] == 0
        api("/issues", dict(issue, request_id=str(uuid4())), credential=owner_last)
        assert owner("deliveries")["items"] == [stopped]
    manage("migrate", "--noinput")
    assert schema(data) == current
    with server(env) as url:
        assert owner("hooks", subscription) == subscribed
        assert owner("contributions", proposal) == held
        assert owner(detail_path) == pending
        assert owner("deliveries")["items"] == [queued]
    print(
        "Disarming the restored copy retired subscriptions without changing the source."
    )
    advice_env = dict(env, GIT_PLATFORM_REVIEW_ROUTES="openai-codex")
    policy_path = "/advice-policy"
    advice_path = "/pulls/1/advice"

    def check_advice_guard():
        # Django commits each reversal separately. Isolate the 0011 guard
        # so a valid reversal of 0012 cannot mask a partial 0011 rollback.
        manage("migrate", "hosting", "0011", "--noinput")
        refused_downgrade(data, advice_env, "0010", "Removing advice would discard")
        manage("migrate", "--noinput")
        assert schema(data) == current

    noop = {"version": "0", "routes": "", "request_id": str(uuid4())}
    with server(advice_env) as url:
        assert api(policy_path, credential=owner_last) == {
            "enabled": [],
            "available": ["openai-codex"],
            "version": 0,
        }
        assert api(advice_path, credential=owner_last) == {"items": [], "next": None}
        assert api(policy_path, noop, credential=owner_last) == {"ok": True}
    # A successful no-op still leaves a receipt that must survive rollback.
    check_advice_guard()
    with server(advice_env) as url:
        change = dict(noop, routes="openai-codex", request_id=str(uuid4()))
        api(policy_path, change, credential=owner_last)
        api(
            "/pulls/1/state",
            {"request_id": str(uuid4()), "generation": "1", "state": "open"},
            credential=owner_last,
        )
        pins = {
            "version": "1",
            "generation": "2",
            "route": "openai-codex",
            "model": "example-model",
            "base_oid": base,
            "head_oid": head,
        }
        preview = api(
            advice_path + "-preview?" + urlencode(pins), credential=owner_last
        )
        assert preview["files"][0]["path"] == "notes"
        share = dict(
            pins,
            actor="alice",
            visibility_version=str(preview["visibility_version"]),
            request_id=str(uuid4()),
            body="Check the notes.",
        )
        saved_advice = api(advice_path, share, credential=owner_last)
        timeline = api(advice_path, credential=owner_last)
        (entry,) = timeline["items"]
        assert entry["id"] == saved_advice["id"] and entry["body"] == share["body"]
        review = api("/pulls/1/review", credential=owner_last)
    check_advice_guard()
    restored = dict(
        env, GIT_PLATFORM_DATA=str(shutil.copytree(data, root / "restored-advice"))
    )
    run(*MANAGE, "disarm_deliveries", cwd=BACKEND, env=restored)
    with server(restored) as url:
        assert api(policy_path, credential=owner_last)["available"] == []
        for payload in (noop, change):
            assert api(policy_path, payload, credential=owner_last) == {"ok": True}
        assert api(advice_path, share, credential=owner_last) == saved_advice
        assert api(advice_path, credential=owner_last) == timeline
        assert api("/pulls/1/review", credential=owner_last) == review
        assert owner(detail_path) == pending
    print(
        "Restored advice and receipts survived disabled routes and disarmed delivery."
    )
    print(
        "Downgrade guards preserved workflows, cancelled runs, releases, reviews and aliases."
    )
    if automation_backend:
        restored = dict(env, GIT_PLATFORM_DATA=str(backup))
        run(
            sys.executable,
            automation_backend / "manage.py",
            "reconcile_automation",
            "1",
            "--cancel-waiting",
            cwd=automation_backend,
            env=restored,
        )
        schema(backup)
        with server(restored, backend=automation_backend) as url:
            assert api(path, workflow, credential=owner_last) == published
            assert api(submit, dispatch, credential=owner_last) == admitted
            restored_runs = api("/automation/runs", credential=owner_last)["items"]
            assert len(restored_runs) == 1
            assert restored_runs[0]["id"] == admitted["id"]
            assert restored_runs[0]["status"] == "cancelled"
        print(
            "The automation server restored its workflow and cancelled the pending job once."
        )
    if discovery_backend:
        upgrade_discovery(
            root, before_landing, discovery_backend, env, git, owner_last, head
        )
        restore_discovery(
            root, before_landing, discovery_backend, env, git, owner_last, head
        )
    if identity_backend:
        restored = shutil.copytree(
            root / "before-discovery", root / "restored-identity"
        )
        run(
            sys.executable,
            identity_backend / "manage.py",
            "shell",
            "-c",
            """
from django.test import Client
from hosting.browse import refs
from hosting.models import Repository, Comment
repo = Repository.objects.get()
review = Comment.objects.get()
assert repo.name == 'relay' and repo.visibility == 'private'
assert refs(repo) == {'main': review.base_oid, 'topic': review.head_oid}
client = Client(HTTP_HOST='127.0.0.1', HTTP_AUTHORIZATION='Bearer ' + input())
assert client.get('/api/v1/repos/1/issues/1').json()['comments'][0]['body'] == 'Issue response'
threads = client.get('/api/v1/repos/1/pulls/1/threads').json()['items']
assert threads[0]['replies'][0]['body'] == 'Old reply'
""",
            stdin=owner_last + "\n",
            cwd=identity_backend,
            env=dict(env, GIT_PLATFORM_DATA=str(restored)),
        )
        print(
            "Pre-discovery application read the offline backup with its original name and Git refs."
        )
    if previous_backend:
        restored = shutil.copytree(root / "before", root / "restored")
        check = """
import secrets
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client
from hosting.models import Comment
from hosting.browse import refs
from hosting.models import Repository
assert Comment.objects.count() == 1
review = Comment.objects.get()
assert review.body == 'Original review'
assert refs(Repository.objects.get()) == {'main': review.base_oid, 'topic': review.head_oid}
client = Client(HTTP_HOST='127.0.0.1', HTTP_AUTHORIZATION='Bearer ' + input())
assert client.get('/api/v1/repos/1').json()['role'] == 'reader'
assert client.get('/api/v1/repos/1/pulls/1').json()['comments'][0]['author'] == 'bob'
browser = Client(HTTP_HOST='127.0.0.1')
password = input()
assert browser.login(username='bob', password=password)
assert browser.get('/api/v1/session').json()['user'] == 'bob'
call_command('revoke_token', 'bob')
user = User.objects.get(username='bob')
user.set_password(secrets.token_urlsafe())
user.save()
assert client.get('/api/v1/repos/1').status_code == 401
assert browser.get('/api/v1/session').json()['user'] is None
assert not browser.login(username='bob', password=password)
assert Comment.objects.get().body == 'Original review'
"""
        run(
            sys.executable,
            previous_backend / "manage.py",
            "shell",
            "-c",
            check,
            stdin=token + "\n" + old_password + "\n",
            cwd=previous_backend,
            env=dict(env, GIT_PLATFORM_DATA=str(restored)),
        )
        print(
            "Previous application read the backup and invalidated restored credentials."
        )
    print(
        "Upgrade retained repository, role, token, Git refs, review and retry identity."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("baselines", nargs="*", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gp-upgrade-") as temp:
        upgrade(
            Path(temp),
            *(path.resolve() for path in args.baselines),
            browser=args.browser,
        )
