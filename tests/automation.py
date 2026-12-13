"""Exercise workflow admission, revocation and protected merges on a disposable host."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from identity import Session
from landing import pin

PROBE = """import os, socket
from pathlib import Path
assert Path.cwd() == Path('/src')
assert Path('revision').read_text() == 'topic'
assert not Path('.git').exists()
assert not Path('/run/docker.sock').exists()
assert 'TEST_HOST_ONLY' not in os.environ
assert 'GIT_PLATFORM_DATA' not in os.environ
assert os.environ['HOME'] == '/tmp'
assert {name for _, name in socket.if_nameindex()} <= {'lo'}
assert os.statvfs('/src').f_flag & os.ST_RDONLY
Path('/tmp/check').write_text('private')
print('checked topic')
"""


def seed(folder, repo, git, cli):
    source = folder / "checkout"
    git("init", "-b", "main", source)

    def local(*args):
        return git("-C", source, *args)

    local("config", "user.name", "Alice")
    local("config", "user.email", "alice@example.invalid")
    local("remote", "add", "origin", repo["clone_url"])
    (source / "probe.py").write_text(PROBE)
    for name in ("main", "topic"):
        if name != "main":
            local("switch", "-c", name)
        (source / "revision").write_text(name)
        local("add", ".")
        local("commit", "-m", name)
        local("push", "origin", name)
    pull = cli(
        "pr",
        "create",
        str(repo["id"]),
        "--base",
        "main",
        "--head",
        "topic",
        "--title",
        "Check the exported revision",
    )
    return str(pull["number"]), local("rev-parse", "main"), local("rev-parse", "topic")


def publish(folder, cli, rid, name, triggers, steps, version=0):
    definition = {
        "branch": "main",
        "triggers": triggers,
        "interval": 10080 if "schedule" in triggers else 0,
        "steps": steps,
    }
    path = folder / (name + ".json")
    raw = json.dumps(definition).encode()
    path.write_bytes(raw)
    args = (rid, name, "--version", str(version), "--file", str(path))
    preview = cli("workflow", "validate", *args)
    write = (
        "workflow",
        "publish",
        *args,
        "--request-id",
        str(uuid4()),
        "--sha256",
        hashlib.sha256(raw).hexdigest(),
    )
    receipt = cli(*write)
    assert cli(*write) == receipt
    path.write_bytes(raw + b"\n")
    cli(*write, error="usage")
    workflow = cli("workflow", "show", rid, str(receipt["id"]))
    assert workflow["definition"] == definition
    assert workflow["expanded"] == preview["expanded"]
    return workflow


def dispatch_tokens(session, password, cli, rid, workflow, base):
    path = "/account/dispatch-tokens"
    grant = {"repo_id": rid, "workflow_id": str(workflow["id"]), "password": password}
    credentials = [
        session.api(path, {**grant, "issuance_id": str(uuid4())}) for _ in range(2)
    ]
    active = cli("auth", "dispatch-tokens")["items"]
    assert len(active) == 2 and all("token" not in row for row in active)
    args = (
        "workflow",
        "dispatch",
        rid,
        str(workflow["id"]),
        "--oid",
        base,
        "--request-id",
        str(uuid4()),
    )
    manual = cli(*args)
    runs = [manual["id"]]
    for credential in credentials:
        token = credential["token"]
        result = cli(*args, token=token)
        assert cli(*args, token=token) == result
        assert cli("run", "show", rid, str(result["id"]))["trigger"] == "external"
        runs.append(result["id"])
        session.api(f"{path}/{credential['id']}/revoke", {"password": password})
        cli(*args, token=token, error="invalid_credentials")
    assert len(set(runs)) == 3 and cli(*args) == manual
    assert not cli("auth", "dispatch-tokens")["items"]
    cli("run", "cancel", rid, str(manual["id"]))
    return runs[1:]


def observations(folder, repo, manage, git, cli, step, head):
    rid = str(repo["id"])
    source = folder / "checkout"
    publish(folder, cli, rid, "observe", ["branch", "schedule", "pull"], [step])

    def scan():
        manage("scan_workflows", rid)
        return cli("run", "list", rid, "--name", "observe")["items"]

    slot_seconds = 10080 * 60
    start = int(time.time()) // slot_seconds
    first = scan()
    assert sorted(row["trigger"] for row in first) == ["branch", "pull", "schedule"]
    second = scan()
    if int(time.time()) // slot_seconds == start:
        assert second == first
    previous = [row for row in first if row["trigger"] == "pull"]
    assert previous[0]["oid"] == head
    git("-C", source, "push", "origin", ":topic")
    assert [row for row in scan() if row["trigger"] == "pull"] == previous
    git("-C", source, "push", "origin", "topic")
    recreated = [row for row in scan() if row["trigger"] == "pull"]
    assert recreated[1:] == previous and recreated[0]["oid"] == head
    assert recreated[0]["id"] > previous[0]["id"]
    for row in cli("run", "list", rid, "--status", "waiting")["items"]:
        cli("run", "cancel", rid, str(row["id"]))
    print("Duplicate scans skipped unchanged tips and observed a recreated source.")


def runner_limits(folder, rid, base, owner, cli, process, manage):
    def command(name, code, seconds):
        return {
            "name": name,
            "argv": ["/usr/bin/python3", "-I", "-c", code],
            "seconds": seconds,
        }

    def submit(name, steps, actor="alice"):
        revision = publish(folder, cli, rid, name, ["manual"], steps)
        receipt = cli(
            "workflow", "dispatch", rid, str(revision["id"]), "--oid", base, actor=actor
        )
        return str(receipt["id"])

    for reason, code, seconds in (
        ("timeout", "import time; time.sleep(10)", 1),
        ("output_limit", "print('x' * 262145)", 10),
        ("exit", "raise SystemExit(7)", 10),
    ):
        job = submit(reason, [command("probe", code, seconds)])
        process(rid)
        row = cli("run", "show", rid, job)
        assert (row["status"], row["reason"]) == ("failed", reason), row
        log = cli("run", "logs", rid, job)
        assert log["truncated"] == (reason == "output_limit")
        if reason == "output_limit":
            assert log["chunks"] == [{"step": "probe", "text": "x" * 262144}]
        elif reason == "exit":
            assert row["steps"][0]["exit_code"] == 7

    def interrupt(name, actor, delay, action):
        job = submit(
            name,
            [
                command("first", "print('not yet published')", 10),
                command("second", f"import time; time.sleep({delay})", 30),
            ],
            actor,
        )
        path = f"/repos/{rid}/automation/runs/{job}"
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(process, rid)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                state = owner.api(path)
                if state["steps"][1]["status"] == "running":
                    break
                if worker.done():
                    worker.result()
                    raise AssertionError(state)
                time.sleep(0.1)
            else:
                raise AssertionError("The second step never started")
            assert state["steps"][0]["status"] == "success"
            assert owner.api(path + "/log")["chunks"] == []
            action(job)
            worker.result(timeout=12)
        return job

    cancelled = interrupt(
        "cancel", "alice", 25, lambda job: cli("run", "cancel", rid, job)
    )
    assert cli("run", "show", rid, cancelled)["status"] == "cancelled"
    manage("grant", "alice/automation", "bob", "writer")
    blocked = interrupt(
        "lost-access", "bob", 4, lambda _: manage("revoke", "alice/automation", "bob")
    )
    result = cli("run", "show", rid, blocked)
    assert (result["status"], result["reason"]) == ("blocked", "permission_changed")
    assert not cli("run", "logs", rid, blocked)["chunks"]
    cli("run", "logs", rid, blocked, actor="bob", error="repository_not_found")
    print(
        "Timeout, output cap, exit failure, cancellation and mid-run access loss passed."
    )


def queue_after_revision_change(folder, repo, number, step, manage, git, cli, process):
    rid = str(repo["id"])
    review = cli("pr", "review", rid, number)
    branch = ("ls-remote", repo["clone_url"], "refs/heads/main")
    merge = ("pr", "merge", rid, number, *pin(review), "--queue", "--method", "squash")

    def check(version, command, expected):
        workflow = publish(folder, cli, rid, "verify", ["pull"], [command], version)
        assert "checks_required" in cli("pr", "review", rid, number)["blockers"]
        job = cli("pr", "run", rid, number, str(workflow["id"]), *pin(review))
        process(rid)
        row = cli("pr", "runner-checks", rid, number)["items"][0]
        assert (row["run_id"], row["status"]) == (job["id"], expected), row

    check(1, step, "success")
    waiting = cli(*merge)
    check(2, dict(step, argv=["/usr/bin/false"]), "failed")
    manage("process_merge_queue", rid)
    assert cli("merge", "show", rid, str(waiting["id"]))["status"] == "blocked"
    assert git(*branch).split()[0] == review["revision"]["base_oid"]
    check(3, step, "success")
    ready = cli(*merge)
    manage("process_merge_queue", rid)
    result = cli("merge", "show", rid, str(ready["id"]))
    assert result["status"] == "merged" and result["result"]["verified"]
    assert git(*branch).split()[0] == result["result"]["oid"]
    print("A failed replacement check blocked publication. A fresh success allowed it.")


def exercise_automation(folder, url, passwords, manage, git, cli, process, check_web):
    repo = cli("repo", "create", "automation")
    rid = str(repo["id"])
    number, base, head = seed(folder, repo, git, cli)
    prefix = f"/repos/{rid}"
    owner = Session(url)
    owner.login("alice", passwords["alice"])
    manage("grant", "alice/automation", "bob", "reader")
    step = {
        "name": "unit",
        "argv": ["/usr/bin/python3", "-I", "-B", "probe.py"],
        "artifact": {"filename": "check"},
        "seconds": 10,
    }
    shared = publish(folder, cli, rid, "shared", [], [step])
    wrapper = publish(folder, cli, rid, "wrapper", [], [{"uses": shared["id"]}])
    workflow = publish(
        folder,
        cli,
        rid,
        "verify",
        ["manual", "external", "pull"],
        [{"uses": wrapper["id"]}],
    )
    assert workflow["expanded"] == [step]
    wid = str(workflow["id"])
    revoked = dispatch_tokens(owner, passwords["alice"], cli, rid, workflow, base)
    for run_id in revoked:
        if process:
            process(rid)
            assert cli("run", "show", rid, str(run_id))["status"] == "blocked"
        else:
            cli("run", "cancel", rid, str(run_id))
    print(
        "Manual and external dispatches kept separate receipts. Revoked credentials failed replay."
    )

    branch = ("--branch", "main")
    cli(
        "policy",
        "set",
        rid,
        *branch,
        "--version",
        "0",
        "--approvals",
        "0",
        "--queue-only",
    )
    require = (
        "workflow",
        "require",
        rid,
        *branch,
        "--workflows",
        "verify",
        "--version",
    )
    cli(*require, "1")
    cli(*require, "1", error="policy_changed")
    cli(*require, "2")
    assert cli("workflow", "requirements", rid, *branch) == {
        "branch": "main",
        "version": 2,
        "workflows": ["verify"],
    }
    cli(
        "policy", "remove", rid, *branch, "--version", "2", error="requirements_present"
    )
    review = cli("pr", "review", rid, number)
    assert "checks_required" in review["blockers"]
    assert review["revision"]["head_oid"] == head
    submit = ("pr", "run", rid, number, wid, *pin(review), "--request-id", str(uuid4()))
    cli(*submit, actor="bob", error="forbidden")
    run_id = str(cli(*submit)["id"])
    assert str(cli(*submit)["id"]) == run_id
    log = ("run", "logs", rid, run_id)
    assert cli(*log, actor="bob") == {
        "chunks": [],
        "expired": False,
        "truncated": False,
    }
    status = ("pr", "runner-checks", rid, number)
    assert cli(*status)["items"][0]["status"] == "waiting"
    if process:
        process(rid)
        assert cli("run", "show", rid, run_id)["status"] == "success"
        assert cli(*log, actor="bob")["chunks"] == [
            {"step": "unit", "text": "checked topic\n"}
        ]
        (artifact,) = cli("run", "artifacts", rid, run_id, actor="bob")["items"]
        output = folder / "result"
        cli("run", "download", rid, run_id, str(artifact["id"]), "--output", output, actor="bob")
        assert output.read_bytes() == b"private"
    if check_web:
        cancelled = check_web(rid, number, run_id, owner)
        jobs = cli("run", "list", rid, "--name", "browser")["items"]
        assert len(jobs) == 1 and str(jobs[0]["id"]) == cancelled
        assert jobs[0]["status"] == "cancelled"
        print(
            "Browser publication, dispatch replay, cancellation and CLI readback passed."
        )
    if process:
        assert cli("pr", "review", rid, number)["blockers"] == ["queue_only"]
        queued = cli(
            "pr", "merge", rid, number, *pin(review), "--queue", "--method", "squash"
        )
        rerun = cli("run", "rerun", rid, run_id)
        assert cli(*status)["items"][0]["run_id"] == rerun["id"]
        assert "checks_required" in cli("pr", "review", rid, number)["blockers"]
        cli("run", "cancel", rid, str(rerun["id"]))
        manage("process_merge_queue", rid)
        assert cli("merge", "show", rid, str(queued["id"]))["status"] == "blocked"
        assert git("ls-remote", repo["clone_url"], "refs/heads/main").split()[0] == base
        print(
            "Isolated PR run passed. A newer cancelled run stopped queued publication."
        )
    else:
        cli("run", "cancel", rid, run_id)
    cli("workflow", "disable", rid, str(shared["id"]))
    assert not cli("workflow", "show", rid, wid)["enabled"]
    publish(folder, cli, rid, "shared", [], [step], version=2)
    assert not cli("workflow", "show", rid, wid)["enabled"]
    cli("pr", "run", rid, number, wid, *pin(review), error="workflow_disabled")
    manage("revoke", "alice/automation", "bob")
    cli(*log, actor="bob", error="repository_not_found")
    listed = owner.api(prefix + "/automation/workflows")
    assert listed == cli("workflow", "list", rid)
    print(
        "Shared policy versions, hidden logs, transitive disabling and revocation passed."
    )
    observations(folder, repo, manage, git, cli, step, head)
    if process:
        runner_limits(folder, rid, base, owner, cli, process, manage)
        queue_after_revision_change(
            folder, repo, number, step, manage, git, cli, process
        )
