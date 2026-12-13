"""Check mirror contracts and owner controls on a disposable installation."""

import argparse
import json
import os
import secrets
import shutil
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from acceptance import BACKEND, MANAGE, PYTHON, ROOT, git_askpass, run, server
from identity import Session
from mirror_peer import peer
from tooling import check_catalog, fixture


def approved_flags(listing):
    (remote,) = listing["remotes"]
    return [
        "--remote",
        remote["name"],
        "--url",
        remote["url"],
        "--revision",
        remote["revision"],
        "--repository",
        listing["repository"],
        "--mode",
        listing["mode"],
        "--mode-version",
        str(listing["mode_version"]),
        "--visibility-version",
        str(listing["visibility_version"]),
    ]


def examples():
    data = fixture("mirrors")
    listing = data["list"]
    (remote,) = listing["remotes"]
    (row,) = listing["items"]
    add = data["create"]
    for key in ("repository", "mode", "mode_version", "visibility_version"):
        assert str(listing[key]) == add[key] == data["custom"][key]
    assert data["reconnect"]["url"] == remote["url"]
    assert data["reconnect"]["revision"] != remote["revision"]
    for key in ("direction", "url", "revision"):
        assert remote[key] == add[key]
    assert remote["name"] == row["remote"] == add["remote"]
    assert row["policy"] == add["policy"] == "exact"
    assert add["confirm"] == "new"
    assert row["branches"] == add["branches"].split(",")
    assert row["total"] == len(row["changes"]) == 2
    assert row["branches"] == [
        change["ref"].removeprefix("refs/heads/") for change in row["changes"]
    ]
    assert row["state"] == "review" and row["id"] == data["created"]["id"]
    assert row["digest"] == data["approve"]["digest"]
    assert str(row["version"]) == data["approve"]["version"]
    assert set(add) == set(data["custom"])
    seen = set()
    for key in ("create", "custom", "approve", "reconnect", "control"):
        request = data[key]
        assert all(type(field) is str for field in request.values())
        identity = UUID(request["request_id"])
        assert identity not in seen and str(identity) == request["request_id"]
        seen.add(identity)
    print("Mirror examples agree on scope, approval and request identity.")


def transfers(
    folder, env, password, token, owner, project, gp, config, review_in_browser=None
):
    actor = dict(
        env,
        GIT_ASKPASS=git_askpass(folder),
        TEST_ACTOR="alice",
        GIT_PLATFORM_TOKEN=token,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    work = folder / "author"
    run("git", "init", "-b", "main", work, env=actor)

    def git(*args):
        return run(
            "git",
            "-c",
            "user.name=Demo",
            "-c",
            "user.email=test@example.invalid",
            *args,
            cwd=work,
            env=actor,
        )

    def commit(text):
        (work / "guide").write_text(text)
        git("add", "guide")
        git("commit", "-m", text)
        return git("rev-parse", "HEAD")

    first = commit("original")
    git("branch", "release")
    git("tag", "-a", "v1", "-m", "annotated")
    tag = git("rev-parse", "v1")
    git("switch", "-c", "unselected")
    hidden = commit("out of scope")
    git("switch", "main")
    git("push", project["clone_url"], "main", "release", "unselected", "refs/tags/v1")

    def row(rid):
        (item,) = gp("list", rid)["items"]
        return item

    def control(action, rid, *args):
        item = row(rid)
        assert gp(
            action, rid, str(item["id"]), "--version", str(item["version"]), *args
        ) == {"ok": True}

    def approve(rid, *, exact=True):
        item = row(rid)
        assert item["state"] == "review", item
        control(
            "approve",
            rid,
            "--digest",
            item["digest"],
            "--confirm-exact" if exact else "--confirm-sync",
        )

    with peer(folder, env, password) as (http, remote):

        def tick(rid):
            result = run(
                PYTHON,
                "-B",
                ROOT / "tests/mirror_peer.py",
                str(http.server_port),
                rid,
                cwd=BACKEND,
                env=dict(env, SSL_CERT_FILE=str(folder / "test.pem")),
            )
            assert password not in result and "git.example.org" not in result
            return row(rid)

        def refs():
            return dict(
                line.split()
                for line in git(
                    "--git-dir=" + str(remote),
                    "for-each-ref",
                    "--format=%(refname) %(objectname)",
                ).splitlines()
            )

        def add(rid, direction):
            gp(
                "add",
                rid,
                direction,
                *approved_flags(gp("list", rid)),
                "--branches",
                "main,release",
                "--tags",
                "--exact",
                "--new-destination",
                "--confirm-preview",
                *(["--on-push"] if direction == "push" else []),
            )

        add("1", "push")
        assert not http.calls
        preview = tick("1")
        assert preview["state"] == "review" and preview["total"] == 3
        assert refs() == {}
        calls = len(http.calls)
        if review_in_browser:
            review_in_browser(preview)
        else:
            approve("1")
        assert row("1")["state"] == "sync_queued"
        assert len(http.calls) == calls and refs() == {}
        assert tick("1")["state"] == "active"
        expected = {
            "refs/heads/main": first,
            "refs/heads/release": first,
            "refs/tags/v1": tag,
        }
        assert refs() == expected
        assert (
            hidden
            not in git(
                "--git-dir=" + str(remote),
                "cat-file",
                "--batch-all-objects",
                "--batch-check=%(objectname)",
            ).splitlines()
        )
        calls = len(http.calls)
        tick("1")
        assert len(http.calls) == calls
        second = commit("advance")
        git("push", project["clone_url"], "main", ":refs/heads/release")
        assert tick("1")["result"] == "synced"
        expected["refs/heads/main"] = second
        del expected["refs/heads/release"]
        assert refs() == expected
        control("remove", "1")
        add("1", "push")
        assert tick("1")["result"] == "not_empty"
        assert refs() == expected

        copy = owner.api("/repos", {"name": "copy"})
        rid = str(copy["id"])
        data = json.loads(config.read_text())
        data["remotes"][0].update(repo_id=copy["id"], direction="pull")
        config.write_text(json.dumps(data))
        gp(
            "add",
            rid,
            "pull",
            *approved_flags(gp("list", rid)),
            "--all-branches",
            "--tags",
            "--exact",
            "--new-destination",
            "--confirm-preview",
        )
        assert tick(rid)["total"] == 2
        assert git("ls-remote", "--refs", copy["clone_url"]) == ""
        approve(rid)
        assert tick(rid)["state"] == "active"
        actual = {
            line.split()[1]: line.split()[0]
            for line in git("ls-remote", "--refs", copy["clone_url"]).splitlines()
        }
        assert actual == expected == refs()

        # This branch was created independently after the first verified sync.
        # The remote's tip is its descendant, so a fast-forward check alone
        # would silently take over the destination branch.
        git("push", copy["clone_url"], f"{first}:refs/heads/notes")
        git("--git-dir=" + str(remote), "branch", "notes", second)
        control("sync", rid)
        stopped = tick(rid)
        assert stopped["state"] == "paused" and stopped["result"] == "conflict"
        assert git("ls-remote", copy["clone_url"], "refs/heads/notes").split() == [
            first,
            "refs/heads/notes",
        ]
        assert refs()["refs/heads/notes"] == second
        control("remove", rid)

        # A new Preserve link can take over this fast-forward on explicit review.
        gp(
            "add",
            rid,
            "pull",
            *approved_flags(gp("list", rid)),
            "--branches",
            "main,notes",
            "--interval",
            "3600",
            "--confirm-preview",
        )
        preview = tick(rid)
        assert preview["policy"] == "preserve" and preview["total"] == 1
        approve(rid, exact=False)
        active = tick(rid)
        assert active["state"] == "active" and active["next_at"] is not None
        third = commit("another change")
        git("push", str(remote), "main", ":refs/heads/notes")
        calls = len(http.calls)
        assert tick(rid) == active and len(http.calls) == calls
        control("sync", rid)
        stopped = tick(rid)
        assert stopped["state"] == "paused" and stopped["result"] == "conflict"
        assert refs()["refs/heads/main"] == third
        actual = {
            line.split()[1]: line.split()[0]
            for line in git("ls-remote", "--refs", copy["clone_url"]).splitlines()
        }
        assert actual == {**expected, "refs/heads/notes": second}
    print(
        "TLS push and pull preserved Git IDs and stopped on independent work and deletions."
    )


def mode_round_trip(owner, gp):
    project = owner.api(
        "/repositories",
        {"request_id": str(uuid4()), "name": "shared", "mode": "public"},
    )
    rid = str(project["id"])
    path = "/repos/" + rid
    before = gp("list", rid)
    credential = secrets.token_urlsafe()
    add = [
        "add",
        rid,
        "push",
        "--repository",
        "alice/shared",
        "--mode",
        "public",
        "--mode-version",
        str(before["mode_version"]),
        "--visibility-version",
        str(before["visibility_version"]),
        "--url",
        "https://git.example.org/org/shared.git",
        "--username",
        "example",
        "--token-stdin",
        "--all-branches",
        "--confirm-preview",
        "--request-id",
        str(uuid4()),
    ]
    saved = gp(*add, stdin=credential + "\n")
    (ready,) = gp("list", rid)["items"]
    assert ready["available"] and credential not in json.dumps(ready)
    for mode in ("hybrid", "public"):
        preview = owner.api(
            path + "/space-preview",
            {
                "action": "mode",
                "space": "",
                "input": json.dumps({"name": "alice/shared", "mode": mode, "seal": ""}),
            },
        )
        owner.api(
            path + "/space-confirm",
            {
                "plan": preview["plan"],
                "sha256": preview["sha256"],
                "request_id": str(uuid4()),
            },
        )
        current = gp("list", rid)
        assert current["mode"] == mode
        assert current["visibility_version"] == before["visibility_version"]
        assert current["mode_version"] > before["mode_version"]
        (stale,) = current["items"]
        assert not stale["available"]
    assert gp(*add, stdin=credential + "\n") == saved
    assert gp("list", rid)["items"] == [stale]
    gp("remove", rid, str(saved["id"]), "--version", str(stale["version"]))
    assert gp("list", rid)["items"] == []
    print("A Public to Hybrid round trip left the owner connection inactive.")


def check_restore(folder, env, password, pending_id):
    copy = shutil.copytree(folder / "data", folder / "restored")
    restored = dict(env, GIT_PLATFORM_DATA=str(copy))
    for _ in range(2):
        run(*MANAGE, "disarm_mirrors", env=restored, cwd=BACKEND)
    with server(restored) as url:
        owner = Session(url)
        owner.login("alice", password)
        links = owner.api("/repos/1/mirrors")["items"]
        assert all(item["state"] == "paused" for item in links)
        held = next(item for item in links if item["id"] == pending_id)
        assert held["result"] == "restored"
        assert held["digest"] is None and held["next_at"] is None
    print("Repeated offline disarm left the restored preview paused.")


def check_owner_access(url, owner, path, password):
    other = Session(url)
    other.api(path, expected=401, error="auth_required")
    other.login("bob", password)
    other.api(path, expected=404, error="repository_not_found")
    owner.api(
        "/repos/1/access",
        {"user": "bob", "role": "writer", "request_id": str(uuid4())},
    )
    other.api(path, expected=403, error="forbidden")
    other.api(path, fixture("mirrors")["custom"], expected=403, error="forbidden")


def exercise(folder, *, tls=False, previous=None, browser=False, screenshots=None):
    secret = secrets.token_urlsafe()
    vault = folder / "vault"
    vault.mkdir(mode=0o700)
    config = folder / "remotes.json"
    config.write_text(
        json.dumps(
            {
                "remotes": [
                    {
                        "name": "archive",
                        "repo_id": 1,
                        "direction": "push",
                        "generation": 1,
                        "host": "git.example.org",
                        "port": 443,
                        "address": "1.1.1.1",
                        "path": "/org/relay.git",
                        "username": "example",
                        "token": secret,
                    }
                ]
            }
        )
    )
    config.chmod(0o600)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "LC_ALL": "C",
        "TMPDIR": str(folder),
        "GIT_PLATFORM_MIRRORS": str(config),
        "GIT_PLATFORM_MIRROR_VAULT": str(vault),
        "GIT_PLATFORM_DATA": str(folder / "data"),
    }

    initial_backend = previous or BACKEND

    def manage(*args, stdin=None):
        return run(
            PYTHON,
            "-B",
            initial_backend / "manage.py",
            *args,
            env=env,
            cwd=initial_backend,
            stdin=stdin,
        )

    manage("migrate", "--noinput")
    password = secrets.token_urlsafe()
    manage("create_user", "alice", "--password-stdin", stdin=password + "\n")
    other_password = secrets.token_urlsafe()
    manage("create_user", "bob", "--password-stdin", stdin=other_password + "\n")
    token = manage("issue_token", "alice")

    def web(origin, *, legacy=False, review=None):
        run(
            "node",
            ROOT / "tests/browser_mirrors.mjs",
            env=os.environ,
            stdin=json.dumps(
                {
                    "url": origin,
                    "password": password,
                    "legacy": legacy,
                    "review": review,
                    "screenshots": str(screenshots) if screenshots else None,
                }
            ),
            timeout=60,
        )

    if previous:
        with server(env, backend=previous) as old:
            user = Session(old)
            user.login("alice", password)
            created = user.api("/repos", {"name": "relay"})
            assert created["id"] == 1
            user.api("/repos/1/mirrors", expected=404, error="not_found")
            message = run(
                PYTHON,
                "-B",
                ROOT / "cli/gp.py",
                "mirror",
                "list",
                "1",
                env=dict(env, GIT_PLATFORM_URL=old, GIT_PLATFORM_TOKEN=token),
                cwd=folder,
                denied=True,
            )
            assert "older" in message.lower() or "support" in message.lower()
            if browser:
                web(old, legacy=True)
        run(*MANAGE, "migrate", "--noinput", env=env, cwd=BACKEND)

    with server(env) as url:
        owner = Session(url)
        owner.login("alice", password)
        if previous:
            project = owner.api("/repos/1")
            old_cli = previous.parent / "cli/gp.py"

            def legacy(*args):
                return json.loads(
                    run(
                        PYTHON,
                        "-B",
                        old_cli,
                        "--json",
                        *args,
                        env=dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token),
                        cwd=folder,
                    )
                )

            assert legacy("repo", "show", "1") == project
            assert legacy("schema")["version"] == 1
            print(
                "Upgraded a populated Hybrid-capable host and checked both client versions."
            )
        else:
            project = owner.api("/repos", {"name": "relay"})
        assert project["id"] == 1
        path = "/repos/1/mirrors"
        initial = owner.api(path)
        check_catalog(owner.api("/schema"))
        assert initial["configuration"] == "ready" and initial["custom"]
        assert initial["repository"] == "alice/relay" and initial["mode"] == "private"
        assert initial["items"] == [] and len(initial["remotes"]) == 1
        check_owner_access(url, owner, path, other_password)

        for direction in ("pull", "push"):
            reserved = dict(
                fixture("mirrors")["custom"],
                request_id=str(uuid4()),
                direction=direction,
                mode_version=str(initial["mode_version"]),
                visibility_version=str(initial["visibility_version"]),
                url="https://git.example.org/git/spaces/1/" + "a" * 32 + ".git",
            )
            owner.api(path, reserved, expected=400, error="invalid_input")
        assert owner.api(path)["items"] == []

        def gp(*args, stdin=None):
            return json.loads(
                run(
                    PYTHON,
                    "-B",
                    ROOT / "cli/gp.py",
                    "--json",
                    "mirror",
                    *args,
                    stdin=stdin,
                    env=dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token),
                    cwd=folder,
                )
            )

        assert gp("list", "1") == initial
        add = [
            "add",
            "1",
            "push",
            *approved_flags(initial),
            "--branches",
            "main,release",
            "--exact",
            "--new-destination",
            "--confirm-preview",
            "--request-id",
            str(uuid4()),
        ]
        created = gp(*add)
        assert created == gp(*add)
        (row,) = owner.api(path)["items"]
        assert row["id"] == created["id"] and row["state"] == "preview_queued"
        assert row["branches"] == ["main", "release"] and row["policy"] == "exact"
        assert row["digest"] is None
        link = str(row["id"])
        if browser:
            web(url)
        else:
            assert gp("pause", "1", link, "--version", str(row["version"])) == {
                "ok": True
            }
        owner.api(
            path + "/" + link + "/remove",
            {"request_id": str(uuid4()), "version": str(row["version"])},
            expected=409,
            error="mirror_changed",
        )
        (paused,) = gp("list", "1")["items"]
        assert paused["state"] == "paused"
        owner.api(
            path + "/" + link + "/reconnect",
            dict(
                fixture("mirrors")["reconnect"],
                version=str(paused["version"]),
                url="https://git.example.org/prefix/git/spaces/1/" + "a" * 32,
            ),
            expected=400,
            error="invalid_input",
        )

        def rotate():
            rotated = json.loads(config.read_text())
            rotated["remotes"][0]["generation"] += 1
            config.write_text(json.dumps(rotated))
            (remote,) = gp("list", "1")["remotes"]
            return remote

        replacement = rotate()
        assert replacement["revision"] != initial["remotes"][0]["revision"]
        reconnect = [
            "reconnect",
            "1",
            link,
            "--version",
            str(paused["version"]),
            "--url",
            replacement["url"],
            "--revision",
            replacement["revision"],
            "--confirm-preview",
            "--request-id",
            str(uuid4()),
        ]
        assert gp(*reconnect) == {"ok": True}
        (reconnected,) = gp("list", "1")["items"]
        assert reconnected["available"] and reconnected["state"] == "preview_queued"
        assert rotate()["revision"] != replacement["revision"]
        assert gp(*reconnect) == {"ok": True}
        (stale,) = owner.api(path)["items"]
        assert not stale["available"] and stale["id"] == reconnected["id"]
        assert gp("remove", "1", link, "--version", str(stale["version"])) == {
            "ok": True
        }
        assert gp(*add) == created
        assert owner.api(path)["items"] == []
        if tls:
            transfers(
                folder,
                env,
                secret,
                token,
                owner,
                project,
                gp,
                config,
                (lambda preview: web(url, review=preview)) if browser else None,
            )
        mode_round_trip(owner, gp)
        if previous:
            pending = owner.api(
                path,
                dict(
                    fixture("mirrors")["custom"],
                    direction="push",
                    mode_version=str(initial["mode_version"]),
                    visibility_version=str(initial["visibility_version"]),
                    url="https://git.example.org/org/backup.git",
                ),
            )
            assert any(
                item["id"] == pending["id"] and item["state"] == "preview_queued"
                for item in owner.api(path)["items"]
            )
    if previous:
        check_restore(folder, env, password, pending["id"])
    print(
        "Owner setup, pause, stale removal and exact replay passed without external sync."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--examples", action="store_true")
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--screenshots", type=Path)
    options = parser.parse_args()
    examples()
    if not options.examples:
        with tempfile.TemporaryDirectory(prefix="gp-mirrors-") as root:
            exercise(
                Path(root),
                tls=options.tls,
                previous=options.previous,
                browser=options.browser,
                screenshots=options.screenshots,
            )
