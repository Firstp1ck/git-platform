"""Check mirror contracts and owner controls on a disposable installation."""

import argparse
import json
import os
import secrets
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from acceptance import BACKEND, MANAGE, PYTHON, ROOT, run, server
from identity import Session
from tooling import check_catalog, fixture


def examples():
    data = fixture("mirrors")
    listing = data["list"]
    (remote,) = listing["remotes"]
    (row,) = listing["items"]
    add = data["create"]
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


def exercise(folder):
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
                        "token": secrets.token_urlsafe(),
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

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, env=env, cwd=BACKEND, stdin=stdin)

    manage("migrate", "--noinput")
    password = secrets.token_urlsafe()
    manage("create_user", "alice", "--password-stdin", stdin=password + "\n")
    token = manage("issue_token", "alice")
    with server(env) as url:
        owner = Session(url)
        owner.login("alice", password)
        project = owner.api("/repos", {"name": "relay"})
        assert project["id"] == 1
        path = "/repos/1/mirrors"
        initial = owner.api(path)
        check_catalog(owner.api("/schema"))
        assert initial["configuration"] == "ready" and initial["custom"]
        assert initial["repository"] == "alice/relay" and initial["mode"] == "private"
        assert initial["items"] == [] and len(initial["remotes"]) == 1
        Session(url).api(path, expected=404, error="repository_not_found")

        def gp(*args):
            return json.loads(
                run(
                    PYTHON,
                    "-B",
                    ROOT / "cli/gp.py",
                    "--json",
                    "mirror",
                    *args,
                    env=dict(env, GIT_PLATFORM_URL=url, GIT_PLATFORM_TOKEN=token),
                    cwd=folder,
                )
            )

        assert gp("list", "1") == initial
        add = [
            "add",
            "1",
            "push",
            "--remote",
            "archive",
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
        assert gp("pause", "1", link, "--version", str(row["version"])) == {"ok": True}
        owner.api(
            path + "/" + link + "/remove",
            {"request_id": str(uuid4()), "version": str(row["version"])},
            expected=409,
            error="mirror_changed",
        )
        (paused,) = gp("list", "1")["items"]
        assert paused["state"] == "paused"
        assert gp("remove", "1", link, "--version", str(paused["version"])) == {
            "ok": True
        }
        assert owner.api(path)["items"] == []
        assert gp(*add) == created
        assert owner.api(path)["items"] == []
    print(
        "Owner setup, pause, stale removal and exact replay passed without external sync."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--examples", action="store_true")
    options = parser.parse_args()
    examples()
    if not options.examples:
        with tempfile.TemporaryDirectory(prefix="gp-mirrors-") as root:
            exercise(Path(root))
