"""Exercise the merge queue through real Git, HTTP sessions and CLI credentials."""

from uuid import uuid4

from identity import Session


def pin(summary):
    revision = summary["revision"]
    return [
        "--generation",
        str(summary["generation"]),
        "--base-oid",
        revision["base_oid"],
        "--head-oid",
        revision["head_oid"],
    ]


def exercise_landing(folder, url, passwords, tokens, manage, git, cli, check_web=None):
    repo = cli("repo", "create", "land")
    rid = str(repo["id"])
    bare = folder / "data" / "repos" / f"{rid}.git"
    remote = repo["clone_url"]
    manage("grant", "alice/land", "bob", "writer")
    source = folder / "author"
    git("init", "-b", "main", source)

    def local(*args, **kwargs):
        return git("-C", source, *args, **kwargs)

    def commit(message):
        local("add", "-A")
        local("commit", "-m", message)
        return local("rev-parse", "HEAD")

    def pull(branch):
        local("push", remote, branch)
        created = cli(
            "pr",
            "create",
            rid,
            "--base",
            "main",
            "--head",
            branch,
            "--title",
            branch,
            "--body",
            "Compare both tips.",
        )
        assert created["state"] == "open"
        return str(created["number"])

    local("config", "user.name", "Alice")
    local("config", "user.email", "alice@example.invalid")
    lines = source / "lines"
    initial = "".join(f"line {i}\n" for i in range(20))
    lines.write_text(initial)
    (source / "obsolete").write_text("remove me\n")
    base = commit("Start")
    local("push", remote, "main")
    aliases = [remote]
    for name in ["intermediate", "finished"]:
        cli("repo", "rename", rid, name)
        aliases.append(cli("repo", "show", rid)["clone_url"])
    assert len(set(aliases)) == 3
    policy = ["policy", "set", rid, "--branch", "main"]
    requirements = ["--approvals", "1", "--checks", "tests", "--queue-only"]
    cli(*policy, "--version", "0", *requirements)
    cli(*policy, "--version", "0", "--approvals", "0", error="policy_changed")
    assert cli("policy", "list", rid)["items"][0]["version"] == 1

    local("switch", "-c", "first")
    lines.write_text(initial.replace("line 0", "first"))
    (source / "obsolete").unlink()
    tool = source / "tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    commit("Replace obsolete file with executable")
    for endpoint in aliases:
        local("push", endpoint, "HEAD:main", denied=True)
        local("push", endpoint, ":main", denied=True)
        assert (
            git("ls-remote", endpoint, "refs/heads/main") == base + "\trefs/heads/main"
        )
    first = pull("first")
    print(
        "Protected main rejected updates and deletions through both aliases and its current name."
    )

    def review(number, **kwargs):
        return cli("pr", "review", rid, number, **kwargs)

    def approve(number, current):
        cli("pr", "decide", rid, number, "approve", *pin(current), actor="bob")
        cli("pr", "check", rid, number, "tests", "success", *pin(current))
        assert review(number)["blockers"] == ["queue_only"]

    def attempt(receipt, status):
        row = cli("merge", "show", rid, str(receipt["id"]))
        assert row["status"] == status, row
        if status != "merged":
            assert row["result"] is None
        return row

    def enqueue(number, current, **kwargs):
        args = [
            "pr",
            "merge",
            rid,
            number,
            *pin(current),
            "--method",
            "squash",
            "--queue",
            "--request-id",
            str(uuid4()),
        ]
        receipt = cli(*args, **kwargs)
        assert cli(*args, **kwargs) == receipt
        attempt(receipt, "waiting")
        return receipt, args

    original = review(first)
    assert original["blockers"] == [
        "approvals_missing",
        "checks_required",
        "queue_only",
    ]
    assert not original["can_decide"] and original["can_report"]
    cli("pr", "decide", rid, first, "approve", *pin(original), error="forbidden")
    cli(
        "pr",
        "check",
        rid,
        first,
        "tests",
        "success",
        *pin(original),
        actor="bob",
        error="forbidden",
    )
    cli(
        "pr",
        "merge",
        rid,
        first,
        *pin(original),
        "--method",
        "merge",
        "--queue",
        error="merge_blocked",
    )
    reviewer = Session(url)
    reviewer.login("bob", passwords["bob"])
    scoped = {}
    for scope in ("read", "write"):
        scoped[scope] = reviewer.api(
            "/account/tokens",
            {
                "repo_id": rid,
                "scope": scope,
                "password": passwords["bob"],
                "issuance_id": str(uuid4()),
            },
        )["token"]
    assert not review(first, token=scoped["read"])["can_decide"]
    assert review(first, token=scoped["write"])["can_decide"]
    decision = ["pr", "decide", rid, first, "approve", *pin(original)]
    cli(*decision, token=scoped["read"], error="forbidden")
    cli(*decision, token=scoped["write"])
    assert review(first)["blockers"] == ["checks_required", "queue_only"]
    cli("team", "set", rid, "reviewers", "writer")
    cli("team", "member", rid, "reviewers", "bob", "add")
    cli("access", "set", rid, "bob", "reader")
    assert review(first)["decisions"][0]["actor"] == "bob"
    cli("team", "member", rid, "reviewers", "bob", "remove")
    assert not review(first, actor="bob")["can_decide"]
    assert review(first)["decisions"] == []
    cli("access", "set", rid, "bob", "writer")
    cli("pr", "check", rid, first, "tests", "success", *pin(original))
    assert review(first)["blockers"] == ["queue_only"]
    tool.write_text("#!/bin/sh\nexit 1\n")
    first_head = commit("Amend tool behavior")
    local("push", remote, "first")
    cli(
        "pr",
        "decide",
        rid,
        first,
        "approve",
        *pin(original),
        actor="bob",
        error="revision_changed",
    )
    updated = review(first)
    assert updated["blockers"] == original["blockers"]
    assert updated["decisions"] == updated["checks"] == []
    approve(first, updated)
    closed, _ = enqueue(first, updated)
    cli("pr", "close", rid, first, "--generation", "1")
    attempt(closed, "cancelled")
    cli("pr", "reopen", rid, first, "--generation", "1")
    current = review(first)
    assert current["generation"] == 2 and current["blockers"] == original["blockers"]
    approve(first, current)
    cancelled, _ = enqueue(first, current)
    cli("merge", "cancel", rid, str(cancelled["id"]))
    attempt(cancelled, "cancelled")

    revoked, _ = enqueue(first, current, actor="bob")
    manage("revoke_token", "bob")
    tokens["bob"] = manage("issue_token", "bob")
    manage("process_merge_queue", rid)
    attempt(revoked, "blocked")
    web = Session(url)
    web.login("bob", passwords["bob"])
    logged_out = web.api(
        f"/repos/{rid}/pulls/{first}/queue",
        {
            "generation": "2",
            "base_oid": base,
            "head_oid": first_head,
            "method": "squash",
            "request_id": str(uuid4()),
        },
    )
    web.api("/logout", {})
    manage("process_merge_queue", rid)
    attempt(logged_out, "blocked")
    assert review(first)["revision"]["base_oid"] == base
    print(
        "New tips and generations invalidated decisions. Revoked and logged-out jobs stayed blocked."
    )

    local("switch", "-c", "second", base)
    lines.write_text(initial.replace("line 19", "last"))
    (source / "note").write_text("independent change\n")
    second_head = commit("Edit the other end")
    second = pull("second")
    other = review(second)
    approve(second, other)
    one, retry = enqueue(first, current)
    two, _ = enqueue(second, other)
    manage("process_merge_queue", rid)
    assert cli(*retry) == one
    attempt(two, "stale")
    assert review(second)["blockers"] == original["blockers"]

    def verify(receipt, prior, head, method):
        row = attempt(receipt, "merged")
        proof = row["result"]
        assert row["method"] == method
        assert proof["verified"] and proof["reachable"]
        expected_parents = [prior, head] if method == "merge" else [prior]
        assert proof["parents"] == expected_parents
        ref = f"refs/git-platform/merges/{row['id']}"
        for suffix, oid in [("source", head), ("result", proof["oid"])]:
            assert git("-C", bare, "rev-parse", f"{ref}/{suffix}") == oid
        local("fetch", aliases[-1], "main")
        landed = local("rev-parse", "FETCH_HEAD")
        assert proof["oid"] == landed
        assert local("show", "-s", "--format=%P", landed).split() == expected_parents
        # Compute the expected tree using a real checkout and the porcelain merge.
        local("switch", "--detach", prior)
        local("merge", "--squash", head)
        assert (
            proof["tree"]
            == local("write-tree")
            == local("rev-parse", landed + "^{tree}")
        )
        local("commit", "-m", "Independent reference merge")
        return landed

    landed = verify(one, base, first_head, "squash")
    local("push", remote, ":first")
    assert attempt(one, "merged")["result"]["verified"]
    assert "refs/git-platform" not in git("ls-remote", remote)
    fresh = review(second)
    approve(second, fresh)
    three, _ = enqueue(second, fresh)
    manage("process_merge_queue", rid)
    tip = verify(three, landed, second_head, "squash")
    clone = folder / "fresh"
    git("clone", aliases[1], clone, actor="bob")
    assert (clone / "lines").read_text() == initial.replace("line 0", "first").replace(
        "line 19", "last"
    )
    assert (clone / "note").read_text() == "independent change\n"
    assert not (clone / "obsolete").exists() and (clone / "tool").stat().st_mode & 0o111
    print(
        "Two separately reviewed squashes matched independent local merges and a fresh clone."
    )

    cli(*policy, "--version", "1", "--approvals", "0")
    local("switch", "-c", "conflicting", base)
    lines.write_text(initial.replace("line 0", "different"))
    commit("Disagree on first line")
    conflict = pull("conflicting")
    failed = cli(
        "pr", "merge", rid, conflict, *pin(review(conflict)), "--method", "merge"
    )
    attempt(failed, "conflict")
    assert git("-C", bare, "rev-parse", "main") == tip
    local("switch", "-c", "third", tip)
    (source / "another").write_text("ready\n")
    third_head = commit("Add a third file")
    third = pull("third")
    direct = cli("pr", "merge", rid, third, *pin(review(third)), "--method", "merge")
    last = verify(direct, tip, third_head, "merge")
    rows = cli("merge", "list", rid)["items"]
    assert len(rows) == len({row["id"] for row in rows}) == 9
    assert all("result" not in row for row in rows)
    assert review(third)["state"] == "merged"
    manage("reconcile_merges", rid)
    assert git("-C", bare, "rev-parse", "main") == last
    print(
        "Conflicting merge left main untouched. Direct merge tree, ordered parents and receipts passed."
    )
    if check_web:
        local("switch", "-c", "browser", last)
        (source / "browser").write_text("web review\n")
        commit("Review from browser")
        number = pull("browser")
        cli(*policy, "--version", "2", "--approvals", "1")
        check_web(rid, number)
        final = review(number)
        assert final["state"] == "merged" and final["attempt"]["result"]["verified"]
        assert len(cli("merge", "list", rid)["items"]) == 10
        assert cli("pr", "reviews", rid, number)["items"][0]["actor"] == "bob"
        print(
            "Browser review and lost merge acknowledgement produced one verified merge."
        )
