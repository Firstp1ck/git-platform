"""Cross-check the scripting catalog against existing public row shapes."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

FIXTURES = Path(__file__).resolve().parents[1] / "docs/fixtures"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_bytes())


def check_catalog(document, *, excerpt=False):
    examples = fixture("tooling")
    expected = examples["schema_example"]
    assert set(document) == set(expected)
    for key in ("version", "base", "limits"):
        assert document[key] == expected[key]
    rows = document["operations"]
    keys = [(row["path"], row["method"]) for row in rows]
    assert keys == sorted(set(keys))
    allowed = examples["generic_writes"]
    excluded = examples["generic_read_exclusions"]
    uploads = {
        row["path"] for row in expected["operations"] if row["body"] == ["$bytes"]
    }
    assert len(uploads) == 4
    assert allowed == sorted(set(allowed))
    assert excluded == sorted(set(excluded))
    if not excerpt:
        assert [
            row["path"] for row in rows if row["method"] == "POST" and row["client"]
        ] == allowed
        assert [
            row["path"] for row in rows if row["method"] == "GET" and not row["client"]
        ] == excluded
    for operation in expected["operations"]:
        assert operation in rows, operation["path"]
    for row in rows:
        assert set(row) == set(expected["operations"][0])
        assert row["method"] in ("GET", "POST")
        assert row["access"] in {
            "public",
            "read",
            "member",
            "participant",
            "collaborate",
            "push",
            "owner",
            "account",
            "bearer",
            "session",
            "recovery",
        }
        assert row["replay"] in {"none", "receipt", "pull", "comment", "issuance"}
        assert row["response"] in {"object", "items", "bytes"}
        assert row["path"].startswith("/") and "//" not in row["path"]
        assert not any(mark in row["path"] for mark in ("?", "#", "%", ".."))
        for key in ("query", "body", "fields"):
            assert row[key] == sorted(set(row[key]))
        assert isinstance(row["client"], bool)
        if row["method"] == "GET":
            assert not row["body"] and row["replay"] == "none"
            assert row["client"] == (row["path"] not in excluded)
        elif row["client"]:
            assert row["path"] in allowed and "request_id" in row["body"]
        if "$bytes" in row["body"]:
            assert row["path"] in uploads and row["body"] == ["$bytes"]
            assert row["method"] == "POST" and row["replay"] == "receipt"
            assert not row["client"]
        elif row["replay"] in ("receipt", "pull", "comment"):
            assert "request_id" in row["body"]
        if row["paging"] is not None:
            paging = row["paging"]
            assert set(paging) == {"cursor", "order", "max", "opt_in"}
            assert paging["cursor"] in row["query"]
            if row["path"] == "/search/code":
                assert paging["order"] == "ranked"
            else:
                assert paging["order"] in {"ascending", "descending"}
            assert type(paging["max"]) is int and paging["max"] > 0
            assert isinstance(paging["opt_in"], bool)
        if row["fields"]:
            assert row["paging"]["opt_in"] and "fields" in row["query"]


def check_fixtures():
    examples = fixture("tooling")
    catalog = examples["schema_example"]
    check_catalog(catalog, excerpt=True)
    distribution = fixture("distribution")
    for kind in ("upload", "package_upload"):
        encoded = distribution[kind + "_header"]
        metadata = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        assert metadata == distribution[kind]
        assert str(UUID(metadata["request_id"])) == metadata["request_id"]
    shapes = {
        "/repos": fixture("responses")["repo"],
        "/repos/{id}/issues": fixture("collaboration")["issues"]["items"][0],
        "/repos/{id}/pulls": fixture("landing")["pull"],
    }
    projected = {row["path"]: row for row in catalog["operations"] if row["fields"]}
    assert shapes.keys() == projected.keys()
    for path, example in shapes.items():
        assert projected[path]["fields"] == sorted(example), path
        page = examples[path.split("/")[-1]]
        assert page["items"][0].keys() <= example.keys()
    config = examples["config"]
    name = config["bindings"][examples["clone"]["directory"]]
    assert config["accounts"][name]["user"] == examples["identity"]["user"]
    assert examples["status"]["identity"] == examples["identity"]
    assert examples["doctor"]["status"] == examples["status"]
    assert examples["doctor"]["repo"] == shapes["/repos"]
    blob = urlsplit(examples["blob_link"]["url"])
    assert blob.path == "/repos/7"
    assert parse_qs(blob.query) == {
        "ref": [examples["push"]["branch"]],
        "path": ["notes.txt"],
        "oid": [fixture("responses")["blob"]["oid"]],
        "line": ["2"],
        "view": ["blob"],
    }
    for link in (examples["push"]["new_pull"], examples["browse"]["url"]):
        url = urlsplit(link)
        assert url.scheme + "://" + url.netloc == config["accounts"][name]["origin"]
        assert url.path.startswith("/repos/7/")
    print(
        "Account selection, schema examples and all three projection field sets agree."
    )


def exercise_tooling(
    folder, url, env, tokens, manage, cli, git, *, password, screenshots
):
    from acceptance import ROOT, run

    client = (sys.executable, ROOT / "cli/gp.py", "--json")
    aliases = dict(
        env,
        GIT_PLATFORM_URL=url,
        GIT_PLATFORM_TOKEN=tokens["bob"],
        GIT_PLATFORM_TOKEN_WORK=tokens["alice"],
        GIT_PLATFORM_TOKEN_READ=tokens["bob"],
    )

    secrets = set(tokens.values())
    for user in tokens:
        for token in tokens.values():
            secrets.add(base64.b64encode(f"{user}:{token}".encode()).decode())

    def gp(*args, cwd=folder, config=aliases, error=None, disclosure=()):
        result = subprocess.run(
            [*client, *args],
            check=False,
            env=config,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=135,
        )
        assert not any(
            value in result.stdout or value in result.stderr for value in secrets
        )
        expected = {None: 0, "account_mismatch": 2, "push_unverified": 3}.get(error, 1)
        assert result.returncode == expected, (
            args[:2],
            result.returncode,
            result.stderr[-300:],
        )
        assert all(value in result.stderr for value in disclosure)
        if error is not None:
            assert not result.stdout
            assert json.loads(result.stderr.splitlines()[-1])["code"] == error
            assert "/pulls/new" not in result.stderr
            return
        return json.loads(result.stdout)

    check_catalog(gp("schema", config=dict(env, GIT_PLATFORM_URL=url)))
    repo = cli("repo", "create", "relay")
    rid = str(repo["id"])
    manage("grant", "alice/relay", "bob", "reader")
    for name, user in (("WORK", "alice"), ("READ", "bob")):
        gp("account", "add", name, "--user", user, "--origin", url)
    config_path = folder / ".config/git-platform/accounts.json"
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert config_path.parent.stat().st_mode & 0o777 == 0o700
    assert not any(value in config_path.read_text() for value in secrets)
    assert gp("auth", "status")["identity"]["user"] == "bob"
    work = ("--account", "WORK")
    read = ("--account", "READ")
    wrong = dict(aliases, GIT_PLATFORM_TOKEN_WORK=tokens["bob"])
    gp(*work, "repo", "show", rid, config=wrong, error="account_mismatch")
    assert gp(*work, "doctor", rid)["upload_pack"] is True

    source = folder / "source : α"
    empty = gp(*work, "repo", "clone", "alice/relay", str(source))
    assert empty["oid"] is None and empty["branch"] == "main"
    gp("account", "bind", "WORK", cwd=source)

    def local(*args):
        return git("-C", source, *args)

    local("config", "user.name", "Alice")
    local("config", "user.email", "alice@example.invalid")
    name = "notes α.txt"
    (source / name).write_text("first\n")
    (source / "old").mkdir()
    (source / "old/readme").write_text("Original directory\n")
    local("add", name, "old/readme")
    local("commit", "-m", "Initial notes")
    base = local("rev-parse", "HEAD")
    push = ("repo", "push", rid, "--branch")
    assert gp(*push, "main", "--oid", base, cwd=source)["new_pull"] is None
    cli("repo", "rename", rid, "relay-core")
    assert gp("doctor", "alice/relay", cwd=source)["alias"] is True
    assert gp("auth", "status", cwd=source)["source"] == "binding"
    assert gp(*read, "auth", "status", cwd=source)["identity"]["user"] == "bob"
    topic = "fix/http"
    local("switch", "-c", topic)
    (source / name).write_text("first\nsecond\n")
    local("commit", "-am", "Second line")
    head = local("rev-parse", "HEAD")
    command = (*push, topic, "--oid", head)
    gp(*read, *command, cwd=source, error="forbidden")
    assert not git("ls-remote", repo["clone_url"], "refs/heads/" + topic)
    refs = local("show-ref")
    # A destination containing the owner's name cannot prove who pushed.
    manage("grant", "alice/relay-core", "bob", "writer")
    raw = gp(
        *read, *command, cwd=source, disclosure=("bob", "alice/relay-core", topic, head)
    )
    manage("grant", "alice/relay-core", "bob", "reader")
    assert raw["oid"] == head and raw["branch"] == topic
    link = urlsplit(raw["new_pull"])
    assert link.path == f"/repos/{rid}/pulls/new"
    assert parse_qs(link.query) == {"ref": [topic]}
    assert local("show-ref") == refs
    assert local("remote", "get-url", "origin") == repo["clone_url"]
    assert git("ls-remote", repo["clone_url"], "refs/heads/" + topic).startswith(head)
    pull = cli(
        "pr",
        "create",
        rid,
        "--base",
        "main",
        "--head",
        topic,
        "--title",
        "Review notes",
    )
    number = str(pull["number"])
    detached = folder / "detached"
    result = gp(*read, "pr", "checkout", "alice/relay", number, str(detached))
    assert result["oid"] == head and result["branch"] is None
    assert git("-C", detached, "rev-parse", "HEAD") == head
    assert git("-C", detached, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert (
        git("-C", detached, "remote", "get-url", "origin")
        == url + "/git/alice/relay-core.git"
    )
    assert (detached / name).read_text() == "first\nsecond\n"
    for checkout in (source, detached):
        git("-C", checkout, "fsck", "--strict")
        assert not any(
            value in (checkout / ".git/config").read_text() for value in secrets
        )
    blob = gp(*read, "browse", rid, "--ref", topic, "--path", name, "--line", "2")
    assert parse_qs(urlsplit(blob["url"]).query) == {
        "ref": [topic],
        "path": [name],
        "line": ["2"],
        "view": ["blob"],
        "oid": [head],
    }
    print(
        "Two accounts, a renamed origin, an unchanged checkout and a detached PR agreed."
    )
    if password:
        file = gp(*read, "browse", rid, "--ref", topic, "--path", name)
        query = parse_qs(urlsplit(blob["url"]).query)
        del query["line"]
        assert parse_qs(urlsplit(file["url"]).query) == query
        for address in (file["url"], blob["url"], raw["new_pull"]):
            assert address.startswith(url + f"/repos/{rid}")
        for phase in ("current", "moved", "missing"):
            if phase == "moved":
                (source / name).write_text("first\nchanged\n")
                local("rm", "old/readme")
                local("commit", "-am", "Move the topic")
                gp(*push, topic, "--oid", local("rev-parse", "HEAD"), cwd=source)
            elif phase == "missing":
                local("push", "origin", ":refs/heads/" + topic)
            run(
                "node",
                ROOT / "tests/browser_tooling.mjs",
                env=os.environ,
                stdin=json.dumps(
                    {
                        "url": url,
                        "blob": blob["url"],
                        "file": file["url"],
                        "newPull": raw["new_pull"],
                        "phase": phase,
                        "rid": rid,
                        "number": number,
                        "password": password,
                        "screenshots": str(screenshots) if screenshots else None,
                    }
                ),
                timeout=45,
            )
        print(
            "Sign-in preserved the links. Moved and deleted branches showed warnings."
        )

    data = Path(env["GIT_PLATFORM_DATA"])
    local("switch", "-c", "lost-reply")
    local("commit", "--allow-empty", "-m", "Simulate a lost acknowledgement")
    tip = local("rev-parse", "HEAD")
    marker = data / "lose-reply"
    marker.touch()
    try:
        gp(
            *push,
            "lost-reply",
            "--oid",
            tip,
            cwd=source,
            error="push_unverified",
            disclosure=("alice", "lost-reply", tip),
        )
    finally:
        marker.unlink()
    assert (data / "lost-replies").read_bytes() == b"1"
    assert git("ls-remote", repo["clone_url"], "refs/heads/lost-reply").startswith(tip)
    print("Git accepted the update once. A lost reply left the push unverified.")

    endpoint = f"/repos/{rid}/issues"
    issue = folder / "issue.json"
    issue.write_text(json.dumps({"title": "First issue", "body": "One write."}))
    submit = (
        *read,
        "api",
        endpoint,
        "--method",
        "POST",
        "--input",
        str(issue),
        "--request-id",
        str(uuid4()),
    )
    first = gp(*submit)
    assert gp(*submit) == first and first["author"] == "bob"
    second = cli("issue", "create", rid, "--title", "Second issue")
    listing = (*read, "api", endpoint, "--query", "limit=1", "--fields", "title")
    rows = [{"title": item["title"]} for item in (second, first)]
    assert gp(*listing) == {"items": rows[:1], "next": second["number"]}
    assert gp(*listing, "--paginate") == {"items": rows, "next": None}
    manage("revoke", "alice/relay-core", "bob")
    gp(*read, "doctor", rid, error="repository_not_found")
    gp(*listing, "--paginate", error="repository_not_found")
    gp("account", "unbind", "--path", str(source), config=env)
    gp("account", "remove", "WORK", config=env)
    assert gp("auth", "status", cwd=source)["source"] == "environment"
    manage("revoke_token", "bob")
    gp(*read, "auth", "status", error="invalid_credentials")
    print(
        "The issue receipt replayed once. Pagination omitted the key and respected revocation."
    )


if __name__ == "__main__":
    check_fixtures()
