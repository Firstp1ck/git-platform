"""Verify the shared contribution examples and drive the live host."""

import json
import os
from pathlib import Path
from uuid import UUID, uuid4


def check_fixtures():
    path = Path(__file__).resolve().parents[1] / "wiki/fixtures/community.json"
    rows = json.loads(path.read_bytes())
    keys = [row["request_id"] for row in rows.values() if "request_id" in row]
    assert len(keys) == len({UUID(key) for key in keys})
    topic = rows["topic"]
    (summary,) = rows["topics"]["items"]
    assert summary.items() <= topic.items()
    (answer,) = topic["messages"]
    assert answer["id"] == topic["answer_id"] == rows["replied"]["id"]
    assert answer["body"] == rows["reply"]["body"]
    assert topic["version"] == int(rows["answer"]["version"]) + 1
    for item in ("moderated", "hidden"):
        assert rows[item]["answer_id"] is None
        assert answer["body"] not in json.dumps(rows[item])
    assert rows["hidden"]["title"] is rows["hidden"]["body"] is None
    proposal = rows["publish"]
    for key, value in rows["preview"].items():
        if key not in ("merge_base_oid", "files"):
            assert proposal[key] == str(value)
    pull = rows["pull"]
    assert pull["head"] == pull["author"] + ":" + proposal["head"]
    assert proposal["head"] == proposal["base"] == pull["base"]
    assert rows["guest_fork"] == {
        **pull["fork"],
        "source_id": None,
        "can_comment": False,
        "can_update": False,
    }
    assert rows["pending_author_fork"] == {
        **rows["guest_fork"],
        "ready": False,
        "can_comment": True,
    }
    assert rows["reopened_fork"] == {**rows["guest_fork"], "generation": 2}
    assert int(rows["update"]["generation"]) == rows["reopened_fork"]["generation"]
    for action, receipt in (("publish", "opened"), ("update", "updated")):
        data = rows[action]
        assert rows[receipt] == {
            "number": pull["number"],
            "head_oid": data["head_oid"],
            "generation": int(data["generation"]) + 1,
        }
    assert pull["fork"]["head_oid"] == proposal["head_oid"]
    assert rows["updated"]["head_oid"] != proposal["head_oid"]
    print("Discussion redaction, answers and fork publication examples agree.")


def discussions(cli, guest, rid, root, version):
    def bob(*args, **kwargs):
        return cli("discussion", *args, actor="bob", **kwargs)

    args = [
        "create",
        rid,
        "--category",
        "qna",
        "--title",
        "Where are the checks?",
        "--body",
        "I want to contribute.",
        "--visibility-version",
        version,
        "--request-id",
        str(uuid4()),
    ]
    saved = bob(*args)
    assert bob(*args) == saved
    number = str(saved["number"])
    detail = root + "/discussions/" + number
    assert guest.api(detail)["can_reply"] is False
    assert bob("show", rid, number)["can_reply"]
    answer = cli(
        "discussion",
        "reply",
        rid,
        number,
        "--body",
        "Run scripts/check.sh.",
        "--visibility-version",
        version,
    )
    reply = str(answer["id"])
    bob("answer", rid, number, reply, "--version", "1")
    assert guest.api(detail)["answer_id"] == answer["id"]
    bob("unanswer", rid, number, "--version", "1", error="discussion_changed")
    assert cli("community", "inbox")["items"][0]["kind"] == "answer"
    assert (
        cli("community", "inbox", actor="bob")["items"][0]["kind"] == "discussion_reply"
    )
    cli("discussion", "hide", rid, number, "--reply", reply, "--version", "2")
    hidden = cli("--anonymous", "discussion", "show", rid, number)
    assert hidden["answer_id"] is None and hidden["messages"][0]["body"] is None
    assert not cli("community", "inbox", actor="bob")["items"]
    cli("discussion", "restore", rid, number, "--reply", reply, "--version", "3")
    assert guest.api(detail)["answer_id"] is None
    bob("answer", rid, number, reply, "--version", "4")
    cli("discussion", "close", rid, number, "--version", "5")
    bob(
        "reply",
        rid,
        number,
        "--body",
        "Thanks!",
        "--visibility-version",
        version,
        error="discussion_unavailable",
    )
    cli("discussion", "reopen", rid, number, "--version", "6")
    filtered = bob("list", rid, "--q", "CHECKS", "--category", "qna", "--state", "open")
    assert [d["number"] for d in filtered["items"]] == [int(number)]
    print(
        "A visitor opened a question, chose an answer and observed moderation and closure."
    )
    return number


def check_runner_exclusion(folder, rid, number, cli, manage):
    from automation import publish
    from landing import pin

    step = {"name": "unit", "argv": ["/usr/bin/true"], "seconds": 10}
    workflow = publish(folder, cli, rid, "unit", ["pull"], [step])
    rule = ["workflow", "require", rid, "--branch", "main", "--version"]
    cli(*rule, "1", "--workflows", "unit")
    review = cli("pr", "review", rid, number)
    assert "checks_required" in review["blockers"]
    manage("scan_workflows", rid)
    cli(
        "pr",
        "run",
        rid,
        number,
        str(workflow["id"]),
        *pin(review),
        error="run_unavailable",
    )
    assert cli("run", "list", rid)["items"] == []
    cli(*rule, "2", "--workflows", "")
    print("A required workflow blocked the fork PR without admitting a job.")


def exercise_community(
    folder, url, passwords, cli, git, guest_git, manage, browser, screenshots
):
    from acceptance import ROOT, run
    from identity import Session
    from landing import pin
    from tooling import check_catalog

    check_fixtures()
    guest = Session(url)
    check_catalog(guest.api("/schema"))
    repo = cli("repo", "create", "garden")
    rid = str(repo["id"])
    root = "/repos/" + rid
    remote = repo["clone_url"]
    src = folder / "author"
    git("init", "-b", "main", src)

    def local(*args, **kwargs):
        return git("-C", src, *args, **kwargs)

    def commit(text):
        (src / "README.md").write_text(text + "\n")
        local("add", "README.md")
        local("commit", "-m", text)
        return local("rev-parse", "HEAD")

    local("config", "user.name", "Test")
    local("config", "user.email", "test@example.invalid")
    base = commit("Garden")
    local("push", remote, "main")
    cli("repo", "visibility", rid, "public", "--confirm", "alice/garden")
    assert not cli("community", "show", rid, actor="bob")["can_post"]
    cli("community", "set", rid, "--outside", "true", "--version", "0")
    community = cli("community", "show", rid, actor="bob")
    assert community["can_post"] and community["can_propose"]
    assert not guest.api(root + "/community")["can_post"]
    version = str(community["visibility_version"])
    topic = discussions(cli, guest, rid, root, version)
    alice = Session(url)
    alice.login("alice", passwords["alice"])

    def scoped(target, scope):
        return alice.api(
            "/account/tokens",
            {
                "repo_id": target,
                "scope": scope,
                "password": passwords["alice"],
                "issuance_id": str(uuid4()),
            },
        )["token"]

    unrelated = cli("repo", "create", "other")
    other = scoped(str(unrelated["id"]), "read")
    reader, writer = scoped(rid, "read"), scoped(rid, "write")
    assert cli("api", "/community-inbox", token=other)["items"] == []
    assert cli("api", "/community-inbox", token=reader)["items"]
    assert not cli("community", "show", rid, token=reader)["can_post"]
    assert cli("community", "show", rid, token=writer)["can_post"]
    cli("pr", "sources", rid, token=writer, error="forbidden")
    post = [
        "discussion",
        "reply",
        rid,
        topic,
        "--body",
        "More checks soon.",
        "--visibility-version",
        version,
    ]
    cli(*post, token=reader, error="forbidden")
    assert cli(*post, token=writer)["id"] > 0
    cli(
        "issue",
        "create",
        rid,
        "--title",
        "Not a member",
        actor="bob",
        error="forbidden",
    )
    fork = cli("repo", "fork", rid, "my-private-copy", actor="bob")
    fid = str(fork["id"])
    copy = cli("repo", "show", fid, actor="bob")
    assert copy["visibility"] == "private"
    assert cli("pr", "sources", rid, actor="bob")["items"] == [
        {"id": int(fid), "name": copy["name"]}
    ]
    upstream = folder / "data" / "repos" / (rid + ".git")
    local("switch", "-c", "private")
    secret = commit("This unrelated branch stays in the fork")
    local("push", copy["clone_url"], "private", actor="bob")
    local("switch", "main")
    first = commit("Document the checks")
    local("push", remote, "main", actor="bob", denied=True)
    local("push", copy["clone_url"], "main", actor="bob")

    def branches(head):
        return ["--base", "main", "--head", head, "--source", fid]

    def preview(*args, head="main"):
        return cli("pr", "preview-fork", rid, *branches(head), *args, actor="bob")

    def flags(data):
        return [
            *branches(data["head"]),
            "--base-oid",
            data["base_oid"],
            "--head-oid",
            data["head_oid"],
            "--visibility-version",
            str(data["visibility_version"]),
            "--upstream-name",
            data["upstream_name"],
            "--source-visibility-version",
            str(data["source_visibility_version"]),
            "--confirm-publish-history",
            "--request-id",
            str(uuid4()),
        ]

    before = preview()
    assert before["base_oid"] == base and before["head_oid"] == first
    assert before["files"] == ["README.md"] and before["generation"] == 0
    git("-C", upstream, "cat-file", "-e", first, denied=True)
    create = [
        "pr",
        "create-fork",
        rid,
        "--title",
        "Local checks",
        "--body",
        "Please review.",
        *flags(before),
    ]
    assert before["upstream_name"] == "garden"
    cli("repo", "rename", rid, "renamed-garden")
    remote = cli("repo", "show", rid)["clone_url"]
    cli(*create, actor="bob", error="visibility_changed")
    git("-C", upstream, "cat-file", "-e", first, denied=True)
    reviewed = preview()
    assert reviewed["upstream_name"] == "renamed-garden"
    create = [*create[:7], *flags(reviewed)]
    receipt = cli(*create, actor="bob", warnings=(base, first))
    number = str(receipt["number"])
    path = root + "/pulls/" + number
    opened = guest.api(path)
    assert opened["fork"]["source_id"] is None and copy["name"] not in json.dumps(
        opened
    )
    assert opened["head"] == "bob:main" and opened["fork"]["ready"]
    ref = opened["fork"]["ref"]
    assert ref == f"refs/git-platform/proposals/{number}/1"
    assert guest_git("ls-remote", remote, ref) == first + "\t" + ref
    git("-C", upstream, "cat-file", "-e", secret, denied=True)
    local("push", remote, ":" + ref, denied=True)
    cli("pr", "close", rid, number, "--generation", "1")
    cli("pr", "reopen", rid, number, "--generation", "1")
    assert guest.api(path)["fork"] == {**opened["fork"], "generation": 2}
    cli(
        "policy",
        "set",
        rid,
        "--branch",
        "main",
        "--version",
        "0",
        "--approvals",
        "1",
        "--queue-only",
    )
    check_runner_exclusion(folder, rid, number, cli, manage)
    current = cli("pr", "review", rid, number)
    cli("pr", "decide", rid, number, "approve", *pin(current))
    waiting = cli(
        "pr", "merge", rid, number, *pin(current), "--method", "merge", "--queue"
    )
    latest = commit("Add the command")
    local("push", copy["clone_url"], "main", actor="bob")
    assert cli(*create, actor="bob") == receipt
    assert guest.api(path + "/files")["revision"]["head_oid"] == first
    dest = folder / "review"
    assert cli("pr", "checkout", rid, number, str(dest))["oid"] == first
    assert git("-C", dest, "rev-parse", "HEAD") == first != latest
    assert git("-C", dest, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git("-C", dest, "remote", "get-url", "origin") == remote
    assert guest.api(path)["fork"]["head_oid"] == first
    assert guest.api(path)["fork"]["can_comment"] is False
    reply = cli(
        "pr",
        "thread",
        rid,
        number,
        "--path",
        "README.md",
        "--line",
        "1",
        "--side",
        "new",
        "--body",
        "Updated wording?",
        *pin(current)[2:],
    )
    cli("pr", "reply", rid, number, str(reply["id"]), "--body", "Yes.", actor="bob")
    updated = preview("--number", number)
    assert updated["head_oid"] == latest and updated["generation"] == 2
    update = ["pr", "update-fork", rid, number, "--generation", "2", *flags(updated)]
    saved = cli(*update, actor="bob")
    assert (
        saved
        == cli(*update, actor="bob")
        == {"number": int(number), "generation": 3, "head_oid": latest}
    )
    stale = cli("merge", "show", rid, str(waiting["id"]))
    assert stale["status"] == "stale"
    current = cli("pr", "review", rid, number)
    assert current["generation"] == 3 and "approvals_missing" in current["blockers"]
    if browser:
        withheld = commit("Still private until publication is confirmed")
        local("push", copy["clone_url"], "main", actor="bob")
        run(
            "node",
            ROOT / "tests/browser_community.mjs",
            env=os.environ,
            stdin=json.dumps(
                {
                    "url": url,
                    "password": passwords["bob"],
                    "rid": rid,
                    "number": number,
                    "topic": topic,
                    "oid": latest,
                    "screenshots": str(screenshots) if screenshots else None,
                }
            ),
            timeout=90,
        )
        messages = cli("discussion", "show", rid, topic)["messages"]
        assert messages[-1]["body"] == "The checks passed locally."
        assert guest.api(path)["fork"]["head_oid"] == latest
        git("-C", upstream, "cat-file", "-e", withheld, denied=True)
        local("switch", "-c", "approved", latest)
    cli("pr", "decide", rid, number, "approve", *pin(current))
    landing = cli(
        "pr", "merge", rid, number, *pin(current), "--method", "merge", "--queue"
    )
    manage("process_merge_queue", rid)
    assert cli("merge", "show", rid, str(landing["id"]))["status"] == "merged"
    assert (
        git("-C", upstream, "show", "-s", "--format=%P", "main") == base + " " + latest
    )
    assert git("-C", upstream, "rev-parse", ref) == first
    assert "refs/git-platform/merges" not in guest_git("ls-remote", remote)
    git("-C", upstream, "cat-file", "-e", secret, denied=True)

    # A second contribution can be squashed even after the author removes
    # the source branch. Its old revision remains fetchable upstream.
    local("fetch", remote, "main")
    parent = local("rev-parse", "FETCH_HEAD")
    local("merge", "--ff-only", parent)
    local("switch", "-c", "followup")
    tip = commit("Explain where to find results")
    local("push", copy["clone_url"], "followup", actor="bob")
    followup = preview(head="followup")
    assert followup["head_oid"] == tip and followup["base_oid"] == parent
    proposal = cli(
        "pr",
        "create-fork",
        rid,
        "--title",
        "Follow up",
        "--body",
        "",
        *flags(followup),
        actor="bob",
    )
    second = str(proposal["number"])
    original = cli("pr", "review", rid, second)
    cli("pr", "decide", rid, second, "approve", *pin(original))
    assert cli("pr", "review", rid, second)["blockers"] == ["queue_only"]
    intermediate = commit("Try a different explanation")
    local("push", copy["clone_url"], "followup", actor="bob")

    def replace(generation, expected):
        data = preview("--number", second, head="followup")
        assert data["generation"] == generation and data["head_oid"] == expected
        result = cli(
            "pr",
            "update-fork",
            rid,
            second,
            "--generation",
            str(generation),
            *flags(data),
            actor="bob",
        )
        assert result["generation"] == generation + 1 and result["head_oid"] == expected

    replace(1, intermediate)
    local("push", copy["clone_url"], ":refs/heads/followup", actor="bob")
    local("push", copy["clone_url"], tip + ":refs/heads/followup", actor="bob")
    replace(2, tip)
    local("push", copy["clone_url"], ":refs/heads/followup", actor="bob")
    revision = cli("pr", "review", rid, second)
    assert revision["revision"] == original["revision"]
    assert revision["generation"] == 3 and "approvals_missing" in revision["blockers"]
    cli("pr", "decide", rid, second, "approve", *pin(revision))
    squash = cli(
        "pr", "merge", rid, second, *pin(revision), "--method", "squash", "--queue"
    )
    manage("process_merge_queue", rid)
    assert cli("merge", "show", rid, str(squash["id"]))["status"] == "merged"
    assert git("-C", upstream, "show", "-s", "--format=%P", "main") == parent
    assert git("-C", upstream, "rev-parse", "main^{tree}") == local(
        "rev-parse", tip + "^{tree}"
    )
    published = guest.api(root + "/pulls/" + second)["fork"]
    assert (
        guest_git("ls-remote", remote, published["ref"])
        == tip + "\t" + published["ref"]
    )
    retained = f"refs/git-platform/proposals/{second}/2"
    assert guest_git("ls-remote", remote, retained) == intermediate + "\t" + retained
    history = folder / "retained"
    guest_git("init", "--bare", history)
    guest_git("-C", history, "fetch", remote, retained)
    assert guest_git("-C", history, "rev-parse", "FETCH_HEAD") == intermediate
    manage("reconcile_proposals", rid)
    cli("repo", "visibility", rid, "private", "--confirm", "alice/renamed-garden")
    assert cli("community", "inbox", actor="bob")["items"] == []
    cli("discussion", "show", rid, topic, actor="bob", error="repository_not_found")
    manage("grant", "alice/renamed-garden", "bob", "reader")
    private = cli("community", "show", rid, actor="bob")
    assert private["can_post"] and not private["can_propose"]
    cli(*post, actor="bob", error="visibility_changed")
    cli(*post[:-1], str(private["visibility_version"]), actor="bob")
    guest.api(root + "/discussions/" + topic, expected=401, error="auth_required")
    print(
        "Private fork history, checkout, explicit update, stale queue and verified merge passed."
    )


if __name__ == "__main__":
    check_fixtures()
