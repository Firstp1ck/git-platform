"""Cross-client acceptance for repository discovery on a disposable installation."""

import os
import time
from uuid import uuid4


def board(cli, rid, issue, pull):
    pid = str(cli("project", "create", rid, "--name", "Release readiness")["id"])
    move = ["project", "move", rid, pid]
    attempt = [*move, "issue", issue, "active", "--request-id", str(uuid4())]
    cli(*attempt)
    cli(*move, "pull", pull, "planned")
    cli(*move, "issue", issue, "done")
    cli(*attempt)
    cli("issue", "close", rid, issue)
    result = cli("--anonymous", "project", "show", rid, pid)
    assert [
        (i["kind"], i["number"], i["column"], i["state"]) for i in result["items"]
    ] == [
        ("pull", int(pull), "planned", "open"),
        ("issue", int(issue), "done", "closed"),
    ]
    cli(*move, "issue", issue, "none", actor="bob", error="forbidden")
    return pid


def renamed(cli, git, guest_git, manage, repo, main):
    rid = str(repo["id"])
    old = repo["clone_url"]
    rename = ["repo", "rename", rid]
    attempt = [*rename, "relay-http", "--request-id", str(uuid4())]
    cli(*attempt)
    cli(*rename, "relay-core")
    cli(*attempt)
    cli(*rename, "relay-core")
    cli(*rename, "relay", error="repo_exists")
    cli("repo", "create", "relay-http", error="repo_exists")
    events = cli("access", "audit", rid)["items"]
    assert [e["subject"] for e in events if e["action"] == "Rename repository"] == [
        "relay-http -> relay-core",
        "relay -> relay-http",
    ]
    current = cli("--anonymous", "repo", "show", rid)
    assert current["name"] == "relay-core" and current["clone_url"] == old.replace(
        "/relay.git", "/relay-core.git"
    )
    for name in ("relay", "relay-http", "relay-core"):
        assert cli("--anonymous", "repo", "resolve", "alice/" + name) == current
        remote = old.replace("/relay.git", "/" + name + ".git")
        assert guest_git("ls-remote", remote, "refs/heads/main").startswith(main)
    manage("grant", "alice/relay", "bob", "writer")
    push = ["-C", "review", "push", old, "HEAD:refs/heads/from-alias"]
    git(*push, actor="bob")
    assert guest_git(
        "ls-remote", current["clone_url"], "refs/heads/from-alias"
    ).startswith(main)
    manage("revoke", "alice/relay-http", "bob")
    git(*push[:-1], "HEAD:refs/heads/denied", actor="bob", denied=True)
    print(
        "Two permanent aliases resolved to the same remote and enforced current grants."
    )


def mixed_search(cli, git, source, rid, fid):
    # Escaping control characters makes the encoded row exceed 1.5 MiB
    # even though the raw match fits the 512 KiB Git output bound.
    repo = cli("repo", "create", "control-text", actor="bob")
    review = source.parent / "review"
    (review / "controls.txt").write_bytes(b"retry " + b"\x01" * 300_000 + b"\n")
    git("-C", review, "add", "controls.txt")
    git(
        "-C",
        review,
        "-c",
        "user.name=Bob",
        "-c",
        "user.email=bob@example.invalid",
        "commit",
        "-m",
        "Exercise escaped search results",
    )
    git("-C", review, "push", repo["clone_url"], "HEAD:refs/heads/main", actor="bob")
    empty = [cli("repo", "create", f"empty-{n}", actor="bob")["id"] for n in range(3)]
    newest = cli("repo", "fork", rid, "latest-copy", actor="bob")
    search = ["code-search", "--query", "retry", "--mode", "literal"]
    first = cli(*search, actor="bob")
    assert [(row["repo"]["id"], row["status"]) for row in first["items"]] == [
        *((i, "empty") for i in reversed(empty)),
        (repo["id"], "too_large"),
        (newest["id"], "ok"),
    ]
    assert first["items"][-1]["items"] and first["next"] == repo["id"]
    second = cli(*search, "--before", str(first["next"]), actor="bob")
    assert [row["repo"]["id"] for row in second["items"]] == [int(rid), int(fid)]
    assert second["next"] is None
    print(
        "Oversized JSON row preserved other matches and the cursor across ranked pages."
    )


def large_transfer(cli, git, source, rid, remote):
    """Test the pack bound across multiple pushes, each below the HTTP limit."""

    def push(size):
        path = source / f"data-{size}.bin"
        path.write_bytes(os.urandom(size * 1024 * 1024))
        git("-C", "source", "add", path.name)
        git("-C", "source", "commit", "-m", "Increase stored pack size")
        git("-C", "source", "push", remote, "HEAD:refs/heads/large")

    # The initial history contains 2 MiB of random data.
    push(61)
    start = time.monotonic()
    target = cli("repo", "fork", rid, "near-limit", actor="bob")
    elapsed = time.monotonic() - start
    clone = cli("repo", "show", str(target["id"]), actor="bob")["clone_url"]
    large = git("-C", "source", "rev-parse", "HEAD")
    assert git("ls-remote", clone, "refs/heads/large", actor="bob").startswith(large)
    push(2)
    key = str(uuid4())
    cli(
        "repo",
        "fork",
        rid,
        "overflow",
        "--request-id",
        key,
        actor="bob",
        error="limit_exceeded",
    )
    assert all(
        row["name"] != "overflow" for row in cli("repo", "list", actor="bob")["items"]
    )
    print(
        f"Live 63 MiB fork took {elapsed:.2f}s. Cumulative oversize fork stayed unpublished."
    )
    return key


def after_restart(cli, rid, key):
    pending = ["repo", "pending-forks"]
    assert cli(*pending)["items"] == []
    page = cli(*pending, actor="bob")
    (item,) = page["items"]
    assert (
        item["source"] is None
        and item["request_id"] == key
        and item["name"] == "overflow"
    )
    cancel = ["repo", "cancel-fork", str(item["id"]), "--confirm", "overflow"]
    cli(*cancel, error="not_found")
    cancel.extend(["--request-id", str(uuid4())])
    cli(*cancel, actor="bob")
    replacement = cli("repo", "create", "overflow", actor="bob")
    cli(*cancel, actor="bob")
    assert cli("repo", "show", str(replacement["id"]), actor="bob") == replacement
    assert cli(*pending, actor="bob") == {"items": [], "next": None}
    cli("repo", "visibility", rid, "public", "--confirm", "alice/relay-core")
    cli(
        "repo",
        "fork",
        rid,
        "overflow",
        "--request-id",
        key,
        actor="bob",
        error="request_id_conflict",
    )
    print(
        "After restart the owner cancelled a hidden-source fork. Late retries preserved the new name."
    )


def exercise_discovery(
    repo, cli, git, guest_git, manage, issue, pull, source, large=False, check_web=None
):
    rid, remote = str(repo["id"]), repo["clone_url"]
    main = git("-C", "source", "rev-parse", "main")
    cli("--anonymous", "profile", "show", "alice", error="not_found")
    cli("profile", "edit", "--bio", "Maintainer of Relay.")
    cli("repo", "visibility", rid, "public", "--confirm", "alice/relay")
    profile = cli("--anonymous", "profile", "show", "alice")
    assert profile["bio"] == "Maintainer of Relay." and profile["repositories"] == 1
    rows = cli("--anonymous", "profile", "activity", "alice")["items"]
    assert len(rows) == profile["contributions"] > 0
    star = ["repo", "star", rid, "--request-id", str(uuid4())]
    cli(*star, actor="bob")
    cli(*star, actor="bob")
    assert [s["user"] for s in cli("repo", "stargazers", rid)["items"]] == ["bob"]
    assert cli("activity", actor="bob")["items"]
    assert cli("notifications", "list", actor="bob")["items"] == []
    pid = board(cli, rid, issue, pull)

    git("-C", "source", "tag", "-a", "v1", "main", "-m", "First release")
    git("-C", "source", "push", remote, "refs/tags/v1")
    attempt = ["repo", "fork", rid, "my-relay", "--request-id", str(uuid4())]
    fork = cli(*attempt, actor="bob")
    assert cli(*attempt, actor="bob") == fork
    fid = str(fork["id"])
    copy = cli("repo", "show", fid, actor="bob")
    assert copy["visibility"] == "private" and copy["owner"] == "bob"
    cli("repo", "show", fid, error="repository_not_found")
    assert cli("issue", "list", fid, actor="bob")["items"] == []
    assert cli("project", "list", fid, actor="bob")["items"] == []
    clone = copy["clone_url"]
    guest_git("ls-remote", clone, denied=True)
    before = git("ls-remote", clone, actor="bob")
    assert before == guest_git("ls-remote", remote) and "refs/tags/v1^{}" in before
    renamed(cli, git, guest_git, manage, repo, main)
    assert git("ls-remote", clone, actor="bob") == before
    assert cli("repo", "social", fid, actor="bob")["source"]["name"] == "relay-core"
    assert all(
        row["repo"] == "relay-core" for row in cli("activity", actor="bob")["items"]
    )
    cli("repo", "visibility", fid, "public", "--confirm", "bob/my-relay", actor="bob")
    assert cli(
        "--anonymous", "explore", "--query", "ALICE/RELAY", "--kind", "original"
    )["items"][0]["id"] == int(rid)
    assert [
        r["id"] for r in cli("--anonymous", "explore", "--kind", "fork")["items"]
    ] == [int(fid)]
    find = [
        "--anonymous",
        "code-search",
        "--query",
        "retry",
        "--mode",
        "symbol",
        "--definitions",
    ]
    hits = cli(*find)
    assert [r["repo"]["id"] for r in hits["items"]] == [int(rid), int(fid)]
    for row in hits["items"]:
        assert row["ref"] == "main" and row["oid"] == main
        assert row["items"] == [
            {
                "path": "src/retry.py",
                "line": 1,
                "text": "def retry(response):",
                "definition": True,
            }
        ]
    regex = cli(
        "--anonymous",
        "code-search",
        "--query",
        "^$",
        "--mode",
        "regex",
        "--repo",
        rid,
        "--ref",
        "fix/http",
    )
    assert {"path": "README.md", "line": 2, "text": ""} in regex["items"][0]["items"]
    print(
        "Profiles, stars, board replay, independent Git refs, symbols and blank regex lines passed."
    )
    if check_web:
        check_web(pid, main)
    mixed_search(cli, git, source, rid, fid)
    key = large_transfer(cli, git, source, rid, remote) if large else None
    cli("repo", "visibility", rid, "private", "--confirm", "alice/relay-core")
    cli("repo", "resolve", "alice/relay", actor="bob", error="repository_not_found")
    cli("project", "show", rid, pid, actor="bob", error="repository_not_found")
    cli(*attempt, actor="bob", error="repository_not_found")
    cli(*star, actor="bob", error="repository_not_found")
    cli("--anonymous", "profile", "show", "alice", error="not_found")
    guest_git("ls-remote", remote, denied=True)
    assert cli("starred", actor="bob")["items"] == []
    assert cli("activity", actor="bob")["items"] == []
    social = cli("repo", "social", fid, actor="bob")
    assert social["source"] is None and social["can_fork"]
    assert cli("--anonymous", "explore", "--kind", "fork")["items"] == []
    assert [r["repo"]["id"] for r in cli(*find)["items"]] == [int(fid)]
    assert guest_git("ls-remote", clone) == before
    print(
        "Unpublishing hid activity, stars, alias, board and parent while preserving the independent copy."
    )
    return key
