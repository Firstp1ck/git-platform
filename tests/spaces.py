"""Live Hybrid release checks on a disposable platform installation."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from acceptance import BACKEND, MANAGE, ROOT, git_askpass, run, server
from identity import Session
from tooling import check_catalog, fixture


def examples():
    data = fixture("spaces")
    space = data["detail"]
    assert data["spaces"]["items"] == [
        {key: space[key] for key in ("id", "name", "version", "role", "sealed")}
    ]
    assert space["id"] == data["preview_request"]["space"] == data["confirmed"]["space"]
    assert data["preview"]["space"] == space["id"]
    assert data["preview"]["readers"] == sorted(
        [row["user"] for row in space["members"]]
        + [json.loads(data["preview_request"]["input"])["user"]]
    )
    assert data["file"]["sha256"] == hashlib.sha256(b"abc").hexdigest()
    summary = data["pulls"]["items"][0]
    assert summary.items() <= data["pull"].items()
    assert data["pull"]["head_oid"] == data["status"]["items"][0]["oid"]
    print(
        "Hybrid mode, audience plan, private review, file and publication examples agree."
    )


def exercise(
    folder,
    previous=None,
    browser=False,
    screenshots=None,
    *,
    legacy_only=False,
    large_history=False,
):
    env = {
        "PATH": os.environ["PATH"],
        "LC_ALL": "C",
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(folder / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if "TMPDIR" in os.environ:
        env["TMPDIR"] = os.environ["TMPDIR"]

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    initial = previous or BACKEND
    run(
        MANAGE[0],
        "-B",
        initial / "manage.py",
        "migrate",
        "--noinput",
        env=env,
        cwd=initial,
    )

    passwords = {user: secrets.token_urlsafe() for user in ("alice", "ben", "dan")}
    accounts = {}
    for user, password in passwords.items():
        setup = (MANAGE[0], "-B", initial / "manage.py")
        run(
            *setup,
            "create_user",
            user,
            "--password-stdin",
            stdin=password + "\n",
            env=env,
            cwd=initial,
        )
        accounts[user] = run(*setup, "issue_token", user, env=env, cwd=initial)
    ask = git_askpass(folder)

    def git(cwd, *args, actor=None, token=None, denied=False, authenticated=False):
        config = env
        if actor:
            config = dict(
                env,
                TEST_ACTOR=actor,
                GIT_ASKPASS=ask,
                GIT_PLATFORM_TOKEN=token or accounts[actor],
            )
            if authenticated:
                # A public remote serves anonymous fetches without challenging Git.
                basic = base64.b64encode(f"{actor}:{accounts[actor]}".encode()).decode()
                config.update(
                    GIT_CONFIG_COUNT="1",
                    GIT_CONFIG_KEY_0="http.extraHeader",
                    GIT_CONFIG_VALUE_0="Authorization: Basic " + basic,
                )
        return run(
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-C",
            cwd,
            *args,
            env=config,
            cwd=folder,
            denied=denied,
        )

    def objects(repo):
        return set(
            git(
                repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines()
        )

    def login(user):
        session = Session(url)
        session.login(user, passwords[user])
        return session

    def check_web(space=None):
        run(
            "node",
            ROOT / "tests/browser_spaces.mjs",
            env=os.environ,
            timeout=65,
            stdin=json.dumps(
                {
                    "url": url,
                    "passwords": {name: passwords[name] for name in ("alice", "dan")},
                    "space": space,
                    "screenshots": screenshots,
                }
            ),
        )

    def gp(*args, actor="alice", cwd=folder, **extra):
        return json.loads(
            run(
                sys.executable,
                "-B",
                ROOT / "cli/gp.py",
                "--json",
                *args,
                cwd=cwd,
                env=dict(
                    env,
                    GIT_PLATFORM_URL=url,
                    GIT_PLATFORM_TOKEN=accounts[actor],
                    **extra,
                ),
            )
        )

    original, author = folder / "original", folder / "author"
    with server(env, backend=initial) as url:
        alice = login("alice")
        project = alice.api("/repos", {"name": "garden"})
        r = "/repos/" + str(project["id"])
        if not previous:
            mode = alice.api(r + "/mode")
            assert mode["enabled"] and mode["mode"] == "private"
            print("Fresh setup supports Hybrid and defaults to Private.")
        alice.api(
            r + "/visibility",
            {
                "visibility": "public",
                "confirm": "alice/garden",
                "request_id": str(uuid4()),
            },
        )
        remote = project["clone_url"]
        git(folder, "init", "-b", "main", author)
        (author / "guide").write_text("Baseline\n")
        git(author, "add", "guide")
        git(author, "commit", "-m", "Start")
        git(author, "push", remote, "main", actor="alice")
        git(folder, "clone", remote, original)
        baseline = objects(original)
        if previous:
            assert gp("repo", "show", "1") == alice.api(r)
            assert gp("schema")["version"] == 1
            for args in (
                ("repo", "mode", "1"),
                ("space", "list", "1"),
                ("repo", "create", "planned", "--mode", "hybrid"),
            ):
                failure = run(
                    sys.executable,
                    "-B",
                    ROOT / "cli/gp.py",
                    "--json",
                    *args,
                    cwd=folder,
                    denied=True,
                    env=dict(
                        env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=accounts["alice"]
                    ),
                )
                assert json.loads(failure.splitlines()[-1])["code"] == "not_found"
            if browser:
                check_web()
                print(
                    "The browser preserved the selected mode on the previous release."
                )
            assert [row["name"] for row in gp("repo", "list")["items"]] == ["garden"]
            print(
                "The current CLI kept the old public project readable and refused to downgrade Hybrid creation."
            )
            if legacy_only:
                return

    if previous:
        manage("migrate", "--noinput")
        manage("migrate", "hosting", "0013", "--noinput")
        manage("migrate", "--noinput")
        assert (folder / "data/platform.sqlite3").is_file()
        manage("enable_hybrid")
        manage("enable_hybrid")
    assert (folder / "data/platform.sqlite3").is_dir()
    if previous:
        refused = run(
            MANAGE[0],
            "-B",
            previous / "manage.py",
            "showmigrations",
            env=env,
            cwd=previous,
            denied=True,
        )
        assert "unable to open database" in refused.lower(), refused[-500:]
    with server(env) as url:
        alice, ben, dan = map(login, ("alice", "ben", "dan"))
        check_catalog(Session(url).api("/schema"))
        if previous:
            old = previous.parent / "cli/gp.py"
            old_env = dict(
                env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=accounts["alice"]
            )
            assert (
                json.loads(
                    run(sys.executable, "-B", old, "--json", "schema", env=old_env)
                )["version"]
                == 1
            )
        public = alice.api(r)["clone_url"]
        git(original, "remote", "set-url", "origin", public)

        def change(action, space="", *, actor="alice", **values):
            session = {"alice": alice, "dan": dan}[actor]
            plan = session.api(
                r + "/space-preview",
                {"action": action, "space": space, "input": json.dumps(values)},
            )
            assert plan["actor"] == actor and plan["project"] == "alice/garden"
            payload = {
                "plan": plan["plan"],
                "sha256": plan["sha256"],
                "request_id": str(uuid4()),
            }
            result = session.api(r + "/space-confirm", payload)
            assert result == session.api(r + "/space-confirm", payload)
            return result["space"]

        assert alice.api(r + "/mode")["mode"] == "public"
        change("mode", mode="hybrid", name="alice/garden", seal="")
        assert gp("repo", "mode", "1")["mode"] == "hybrid"
        if previous:
            legacy = run(
                sys.executable, "-B", old, "--json", "repo", "show", "1", env=old_env
            )
            assert json.loads(legacy)["clone_url"] == public
        git(original, "fetch")
        assert objects(original) == baseline
        # Direct pushes are independent of space names and file selection.
        git(author, "switch", "-c", "public-notes")
        (author / "intro").write_text("An ordinary public change\n")
        git(author, "add", "intro")
        git(author, "commit", "-m", "Public note")
        git(author, "push", public, "public-notes", actor="alice", denied=True)
        store = next((folder / "data/hybrid").glob("*.git"))
        assert objects(store) == baseline
        change("scope", branches=["public-notes"], paths=["intro"])
        git(author, "push", public, "public-notes", actor="alice")
        git(original, "fetch")
        assert (
            git(original, "show", "origin/public-notes:intro")
            == "An ordinary public change"
        )
        baseline = objects(original)
        (author / "extra").write_text("Outside public scope")
        git(author, "add", "extra")
        git(author, "commit", "-m", "Outside the selection")
        git(author, "rm", "extra")
        git(author, "commit", "-m", "Back to the original tree")
        git(author, "push", public, "public-notes", actor="alice", denied=True)
        assert objects(store) == baseline
        alice.api(
            r + "/visibility",
            {
                "visibility": "private",
                "confirm": "alice/garden",
                "request_id": str(uuid4()),
            },
            expected=409,
            error="mode_transition_required",
        )
        sid = change("create", name="Release", base="main")
        s = r + "/spaces/" + sid
        change("invite", sid, user="ben", team="", role="contributor")
        alice.api(
            r + "/access", {"request_id": str(uuid4()), "user": "dan", "role": "writer"}
        )
        assert dan.api(r)["can_push"]
        assert dan.api(r + "/spaces") == {"items": []}
        dan.api(s, expected=404, error="not_found")
        detail = gp("space", "show", "1", sid, actor="ben")
        assert detail["role"] == "contributor"

        def credential():
            return ben.api(
                s + "/tokens",
                {
                    "password": passwords["ben"],
                    "issuance_id": str(uuid4()),
                    "scope": "write",
                    "version": str(ben.api(s)["version"]),
                },
            )["token"]

        path = folder / "private"
        token = credential()
        private = detail["clone_url"]
        git(folder, "ls-remote", private, actor="ben", denied=True)
        git(
            folder,
            "clone",
            "-c",
            "credential.useHttpPath=true",
            private,
            path,
            actor="ben",
            token=token,
        )
        git(path, "switch", "-c", "candidate")
        git(path, "push", "-u", "origin", "candidate", actor="ben", token=token)
        change(
            "rule",
            sid,
            branch="candidate",
            base="main",
            paths=["guide"],
            pushers=["ben"],
            additions=False,
            deletions=False,
        )
        (path / "draft").write_text("Withdrawn\n")
        git(path, "add", "draft")
        git(path, "commit", "-m", "Unreleased")
        draft = git(path, "rev-parse", "HEAD:draft")
        git(path, "push", actor="ben", token=token, denied=True)
        git(path, "fetch", actor="ben", token=token)
        token_id = str(ben.api(s)["tokens"][0]["id"])
        consent = gp("space", "consent", "1", sid, "--token-id", token_id, actor="ben")
        gp(
            "space",
            "confirm",
            "1",
            "--plan",
            consent["plan"],
            "--sha256",
            consent["sha256"],
            actor="ben",
        )
        git(path, "push", actor="ben", token=token)
        git(path, "rm", "draft")
        git(path, "commit", "-m", "Private deletion")
        git(path, "push", actor="ben", token=token)
        git(original, "fetch")
        assert objects(original) == baseline
        (path / "brief").write_text("Transient draft")
        git(path, "add", "brief")
        git(path, "commit", "-m", "Temporary")
        transient = git(path, "rev-parse", "HEAD:brief")
        git(path, "rm", "brief")
        (path / "guide").write_text("Approved edit\n")
        (path / "budget").write_text("Private budget\n")
        git(path, "add", "guide", "budget")
        git(path, "commit", "-m", "Internal description")
        tip = git(path, "rev-parse", "HEAD")
        git(path, "push", actor="ben", token=token)
        assert (
            git(
                path,
                "ls-remote",
                "origin",
                "refs/heads/candidate",
                actor="ben",
                token=token,
            ).split()[0]
            == tip
        )
        status = gp("space", "status", "1", sid)["items"][0]
        assert status["state"] == "published" and status["oid"] == tip
        git(original, "fetch")
        released = status["public_oid"]
        assert git(original, "show", released + ":guide") == "Approved edit"
        assert git(original, "ls-tree", "--name-only", released) == "guide"
        assert "Internal description" not in git(original, "log", "-1", released)
        hidden = {tip, draft, transient, git(path, "rev-parse", "HEAD:budget")}
        assert not hidden & objects(original)
        assert not hidden & objects(next((folder / "data/hybrid").glob("*.git")))
        assert Session(url).api(r + "/pulls/" + str(status["pull"]))["state"] == "open"
        print(
            "Old public clone, staged push, consent renewal and automatic publication passed."
        )

        def public_objects(oid):
            return {
                oid,
                git(original, "rev-parse", oid + "^{tree}"),
                git(original, "rev-parse", oid + ":guide"),
            }

        allowed = baseline | public_objects(released)
        assert objects(original) == objects(store) == allowed
        for actor in ("alice", "ben"):
            git(original, "fetch", actor=actor, authenticated=True)
            assert objects(original) == allowed
        fresh = folder / "fresh-public"
        git(folder, "clone", public, fresh)
        assert objects(fresh) == allowed
        for remote_ref in ("refs/heads/candidate", tip, draft):
            git(original, "fetch", "origin", remote_ref, denied=True)
        clone = folder / "second-private"
        gp(
            "space",
            "clone",
            "1",
            sid,
            clone,
            actor="ben",
            GIT_PLATFORM_SPACE_TOKEN=token,
        )
        assert git(clone, "rev-parse", "origin/candidate") == tip
        if large_history:
            # Every individual transfer fits, but the accumulated pack exceeds
            # the gateway's 64 MiB transfer budget before the final tiny push.
            git(clone, "switch", "-c", "accumulated", "origin/candidate")
            for index, size in enumerate([23 * 1024 * 1024] * 3 + [1]):
                (clone / f"private-{index}").write_bytes(os.urandom(size))
                git(clone, "add", "-A")
                git(clone, "commit", "-m", "Internal data")
                git(clone, "push", "origin", "accumulated", actor="ben", token=token)
            expected = git(clone, "rev-parse", "HEAD")
            actual = git(
                clone,
                "ls-remote",
                "origin",
                "refs/heads/accumulated",
                actor="ben",
                token=token,
            )
            assert actual.split() == [expected, "refs/heads/accumulated"]
            assert objects(store) == allowed
            print("A one-byte addition succeeded after 69 MiB of private history.")
        (path / "guide").write_text("Second public edit\n")
        (path / "budget").write_text("Internal revision\n")
        git(path, "commit", "-am", "Internal revisions")
        tip = git(path, "rev-parse", "HEAD")
        hidden.update((tip, git(path, "rev-parse", "HEAD:budget")))
        branch = ("1", sid, "--branch", "candidate")
        preview = gp("space", "preview", *branch, actor="ben", cwd=path)
        assert (
            preview["advisory"] and preview["oid"] == tip and not preview["conflicts"]
        )
        changes = {row["path"]: row for row in preview["changes"]}
        assert set(changes) == {"budget", "guide"}
        assert (
            changes["guide"]["selected"]
            and changes["guide"]["text"] == "Second public edit\n"
        )
        assert not changes["budget"]["selected"] and "text" not in changes["budget"]
        assert objects(store) == allowed
        pushed = gp(
            "space",
            "push",
            *branch,
            actor="ben",
            cwd=path,
            GIT_PLATFORM_SPACE_TOKEN=token,
        )
        assert pushed["oid"] == tip
        update = gp("space", "status", "1", sid, "--branch", "candidate")["items"][0]
        assert update["state"] == "published" and update["oid"] == tip
        assert update["pull"] == status["pull"]
        git(original, "fetch")
        assert git(original, "rev-parse", update["public_oid"] + "^") == released
        released = update["public_oid"]
        allowed |= public_objects(released)
        assert git(original, "show", released + ":guide") == "Second public edit"
        assert objects(original) == objects(store) == allowed
        print(
            "Plain Git and gp retained both private commits and updated the same public PR."
        )

        version = str(ben.api(s)["version"])
        payload = folder / "notes.txt"
        payload.write_bytes(b"Private handout")
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        upload = (
            "space",
            "upload",
            "1",
            sid,
            payload,
            "--version",
            version,
            "--sha256",
            digest,
            "--request-id",
            str(uuid4()),
        )
        receipt = gp(*upload, actor="ben")
        assert gp(*upload, actor="ben") == receipt
        file_id = str(receipt["id"])
        copy = folder / "received.txt"
        metadata = gp("space", "download", "1", sid, file_id, "--output", copy)
        assert (
            metadata["sha256"] == digest and copy.read_bytes() == payload.read_bytes()
        )
        content = s + "/files/" + file_id + "/content"
        dan.api(content, expected=404, error="not_found")
        base = git(path, "rev-parse", "main")
        number = gp(
            "space",
            "pr",
            "create",
            "1",
            sid,
            "--base",
            "main",
            "--head",
            "candidate",
            "--version",
            version,
            "--base-oid",
            base,
            "--head-oid",
            tip,
            "--title",
            "Private review",
            actor="ben",
        )["number"]
        pr = s + "/pulls/" + str(number)
        review = alice.api(pr)
        assert "budget" in review["files"] and review["head_oid"] == tip
        rendered = run(
            sys.executable,
            "-B",
            ROOT / "cli/gp.py",
            "space",
            "pr",
            "show",
            "1",
            sid,
            str(number),
            cwd=folder,
            env=dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=accounts["ben"]),
        )
        assert all(value in rendered for value in ("Private review", "budget", tip))
        dan.api(pr, expected=404, error="not_found")
        if browser:
            check_web(sid)
            feedback, notes = gp("space", "files", "1", sid, actor="ben")["items"]
            assert (
                feedback["filename"] == "feedback.txt" and notes["id"] == receipt["id"]
            )
            received = folder / "feedback.txt"
            gp(
                "space",
                "download",
                "1",
                sid,
                str(feedback["id"]),
                "--output",
                received,
                actor="ben",
            )
            assert received.read_bytes() == b"Browser feedback"
            assert (
                ben.api(pr)["comments"][-1]["body"] == "Checked in the private review."
            )
        for action in ("approve", "merge"):
            alice.api(
                pr + "/actions",
                {
                    "action": action,
                    "body": "",
                    "version": version,
                    "generation": str(review["generation"]),
                    "base_oid": base,
                    "head_oid": tip,
                    "request_id": str(uuid4()),
                },
            )
        assert ben.api(pr)["state"] == "merged"
        git(original, "fetch")
        assert not hidden & objects(original)
        # A net removal across the publication boundary pauses export.
        git(path, "rm", "budget")
        (path / "guide").write_text("Hold this revision\n")
        git(path, "commit", "-am", "Withdraw and edit")
        warning = gp("space", "preview", *branch, actor="ben", cwd=path)
        assert any("removal" in c.lower() for c in warning["conflicts"])
        git(path, "push", actor="ben", token=token)
        assert alice.api(s + "/status")["items"][0]["state"] == "held"
        assert not alice.api(s)["rules"][0]["active"]
        git(original, "fetch")
        assert objects(original) == objects(store) == allowed
        assert git(path, "rev-parse", "HEAD") not in objects(original)
        old_remote = git(path, "remote", "get-url", "origin")
    restored = shutil.copytree(folder / "data", folder / "restored")
    recovery_env = dict(env, GIT_PLATFORM_DATA=str(restored))
    for command in (("disarm_spaces",), ("disarm_spaces",), ("reconcile_spaces", "1")):
        run(*MANAGE, *command, cwd=BACKEND, env=recovery_env)
    with server(recovery_env) as url:
        recovered = login("ben")
        recovered.api(s, expected=404, error="not_found")
        git(
            path,
            "ls-remote",
            url + "/" + old_remote.split("/", 3)[-1],
            actor="ben",
            token=token,
            denied=True,
        )
    with server(env) as url:
        alice, ben = login("alice"), login("ben")
        public = alice.api(r)["clone_url"]
        git(original, "remote", "set-url", "origin", public)
        git(path, "remote", "set-url", "origin", ben.api(s)["clone_url"])
        git(path, "ls-remote", "origin", actor="ben", token=token)
        change("remove", sid, user="ben")
        ben.api(content, expected=404, error="not_found")
        ben.api(pr, expected=404, error="not_found")
        git(path, "ls-remote", "origin", actor="ben", token=token, denied=True)
        # Give the existing public writer one upload, without its original review.
        dan = login("dan")
        target = change("create", name="Handouts", base="")
        handouts = r + "/spaces/" + target
        alice.api(
            r + "/teams",
            {"name": "design", "role": "reader", "request_id": str(uuid4())},
        )

        def membership(action):
            alice.api(
                r + "/teams/members",
                {
                    "user": "dan",
                    "action": action,
                    "name": "design",
                    "request_id": str(uuid4()),
                },
            )

        membership("add")
        change("invite", target, user="", team="design", role="viewer")
        change("copy", sid, file_id=file_id, destination=target)
        (item,) = dan.api(handouts + "/files")["items"]
        assert item["sha256"] == digest
        assert dan.api(handouts + "/pulls")["items"] == []
        dan.api(s, expected=404, error="not_found")
        membership("remove")
        dan.api(handouts, expected=404, error="not_found")
        membership("add")
        dan.api(handouts, expected=404, error="not_found")
        alice.api(
            r + "/space-preview",
            {
                "action": "mode",
                "space": "",
                "input": json.dumps(
                    {"mode": "public", "name": "alice/garden", "seal": sid}
                ),
            },
            expected=400,
            error="invalid_input",
        )
        assert alice.api(r + "/mode")["mode"] == "hybrid"
        assert len(alice.api(r + "/spaces")["items"]) == 2
        print(
            "A team saw just its approved copy. Rejoining did not restore a withdrawn seat."
        )
        change(
            "mode",
            mode="public",
            name="alice/garden",
            seal=",".join(sorted((sid, target))),
        )
        assert gp("repo", "mode", "1")["mode"] == "public"
        alice.api(s, expected=404, error="not_found")
        git(original, "fetch")
        assert not hidden & objects(folder / "data/repos/1.git")
        assert not hidden & objects(original)
        print(
            "A separate private review, verified upload, revocation and sealed exit passed."
        )
        for mode in ("private", "public", "hybrid"):
            name = "empty-" + mode
            created = gp("repo", "create", name, "--mode", mode)
            assert gp("repo", "mode", str(created["id"]))["mode"] == mode
            if mode == "private":
                private_id = str(created["id"])
        decision = folder / "mode.json"
        for source, target_mode in (("private", "hybrid"), ("hybrid", "private")):
            decision.write_text(
                json.dumps(
                    {"name": "alice/empty-private", "mode": target_mode, "seal": ""}
                )
            )
            plan = gp("space", "plan", private_id, "mode", "--input", decision)
            assert plan["actor"] == "alice" and plan["project"] == "alice/empty-private"
            assert gp("repo", "mode", private_id)["mode"] == source
            confirmation = (
                "space",
                "confirm",
                private_id,
                "--plan",
                plan["plan"],
                "--sha256",
                plan["sha256"],
                "--request-id",
                str(uuid4()),
            )
            assert gp(*confirmation) == gp(*confirmation) == {"ok": True, "space": None}
            assert gp("repo", "mode", private_id)["mode"] == target_mode
        change("mode", mode="hybrid", name="alice/garden", seal="")
        assert {
            item["id"] for item in alice.api(r + "/spaces")["items"] if item["sealed"]
        } == {sid, target}
        change("restore", sid)
        assert [seat["user"] for seat in alice.api(s)["members"]] == ["alice"]
        assert not any(rule["active"] for rule in alice.api(s)["rules"])
        ben.api(s, expected=404, error="not_found")
        print("New repositories kept the chosen mode. Re-entry required fresh sharing.")

        change("delegate", user="dan", enabled=True)
        dan.api(s, expected=404, error="not_found")
        managed = change("create", actor="dan", name="Design review", base="")
        resource = r + "/spaces/" + managed
        assert dan.api(resource)["role"] == "manager"
        change("invite", managed, actor="dan", user="ben", team="", role="viewer")
        version = str(dan.api(resource)["version"])
        shared = gp(
            "space", "upload", "1", managed, payload, "--version", version, actor="dan"
        )
        assert ben.api(resource + "/files")["items"][0]["id"] == shared["id"]
        ben.api(s, expected=404, error="not_found")
        change("delegate", user="dan", enabled=False)
        dan.api(resource, expected=404, error="not_found")
        assert alice.api(resource)["role"] == "owner"
        print(
            "A co-maintainer shared an upload without gaining access to the owner's other space."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples", action="store_true")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--screenshots")
    parser.add_argument("--legacy-only", action="store_true")
    parser.add_argument("--large-history", action="store_true")
    options = parser.parse_args()
    if options.legacy_only and not options.previous:
        parser.error("--legacy-only requires --previous")
    examples()
    if not options.examples:
        with tempfile.TemporaryDirectory() as root:
            exercise(
                Path(root),
                options.previous,
                options.browser,
                options.screenshots,
                legacy_only=options.legacy_only,
                large_history=options.large_history,
            )
