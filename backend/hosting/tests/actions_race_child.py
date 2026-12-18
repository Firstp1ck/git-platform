"""Child process for the M5b concurrency race tests. Test-only; not collected as a test module.

Run as `python -B -m hosting.tests.actions_race_child ROLE` from `backend/` with
DJANGO_SETTINGS_MODULE, GIT_PLATFORM_DATA and a JSON payload on stdin. The last stdout line is a
JSON report; a failure exits non-zero with its traceback on stderr.

Contender roles also receive RACE_READY_FD and RACE_GO_FD. The child writes one line to the first
when it reaches the contested operation, then blocks on the second until the parent writes `g`.
Every database write goes through the real production code; the only instrumentation wraps
`graph.run_evaluator` (to pause after the real evaluation, outside any transaction or repository
lock) and `concurrency.reserve` (to time the real call). Credentials stay inside this process and
are never printed.
"""

import io
import json
import os
import select
import sys
import time
import traceback
from pathlib import Path
from unittest import mock
from uuid import uuid4

import django

PASSWORD = "local-test"
MACHINE = "m-durable"


class BarrierError(RuntimeError):
    pass


def rendezvous(label, timeout):
    """Announce arrival and wait for the parent's release. Returns (arrived_ns, released_ns)."""
    ready, go = int(os.environ["RACE_READY_FD"]), int(os.environ["RACE_GO_FD"])
    arrived = time.monotonic_ns()
    os.write(ready, f"{label}\n".encode())
    readable, _, _ = select.select([go], [], [], timeout)
    if not readable:
        raise BarrierError(f"no release within {timeout} seconds at {label}")
    # EOF means the parent went away; never proceed without an explicit release.
    if os.read(go, 1) != b"g":
        raise BarrierError(f"parent closed the barrier at {label}")
    return arrived, time.monotonic_ns()


def client(token=None):
    from django.test import Client

    extra = {"HTTP_HOST": "127.0.0.1:8000"}
    if token is not None:
        extra["HTTP_AUTHORIZATION"] = "Bearer " + token
    return Client(enforce_csrf_checks=True, **extra)


def member():
    from hosting.tests.base import issue

    return client(issue("alex"))


def post(c, path, body, **extra):
    resp = c.post(path, json.dumps(body), content_type="application/json", **extra)
    if resp.status_code != 200:
        raise AssertionError(f"POST {path} answered {resp.status_code}: {resp.content[:500]!r}")
    return resp.json()


def dispatch(payload):
    from hosting.models import ActionRun

    run = post(
        member(),
        f"/api/v1/repos/{payload['repo_id']}/actions/{payload['policy_id']}/dispatch",
        {"ref": payload["commit"], "inputs": {"lane": payload["lane"]}, "request_id": str(uuid4())},
    )
    return ActionRun.objects.get(pk=run["id"]).attempts.get().pk


class Supervisor:
    """The supervisor HTTP protocol, as the M5 test helpers drive it."""

    def __init__(self, name):
        from hosting.actions import workers
        from hosting.models import ActionPool

        _sup, self._token = workers.enroll_supervisor(
            ActionPool.objects.get(name="linux-default"), name, machine_id=MACHINE
        )
        self._client = client()

    def post(self, path, body):
        return post(self._client, path, body, HTTP_AUTHORIZATION="Bearer " + self._token)

    def poll(self, scope):
        from hosting.tests.test_actions_m2 import IMAGE_DIGEST, _valid_enforcement

        return self.post(
            "/api/v1/actions/supervisor/poll",
            {
                "machine_id": MACHINE,
                "scope_id": scope,
                "image_digest": IMAGE_DIGEST,
                "protocol_version": 1,
                "enforcement": _valid_enforcement(),
            },
        )["job"]

    def start(self, claimed, scope):
        """Take the permit and run every step; return a function that sends one observation."""
        cid = claimed["claim_id"]
        sequence = iter(range(1, 1000))

        def observe(kind, body):
            n = next(sequence)
            return self.post(
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": n,
                    "message_id": f"{cid}-{n}",
                    "kind": kind,
                    "job_digest": claimed["job_digest"],
                    "machine_id": MACHINE,
                    "scope_id": scope,
                    "payload": body,
                },
            )

        permit = self.post(
            f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
        )
        observe("launch_ack", {"permit_id": permit["permit_id"]})
        for step in claimed["plan"]["steps"]:
            observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
        observe(
            "cleanup_proof",
            {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
        )
        return observe


def role_setup(payload):
    """Accounts, repository, approved workflows and the runner pool for every race lane."""
    from django.conf import settings
    from django.core.management import call_command

    from hosting.actions import workers
    from hosting.tests.base import client_for, git
    from hosting.tests.test_actions_m2 import IMAGE_DIGEST

    for name in ("lab", "alex"):
        with mock.patch("sys.stdin", io.StringIO(PASSWORD + "\n")):
            call_command("create_user", name, "--password-stdin", stdout=io.StringIO())
    owner = client_for("lab")
    repo = post(owner, "/api/v1/repos", {"name": "relay"})
    call_command("grant", "lab/relay", "alex", "writer", stdout=io.StringIO())
    bare = Path(settings.DATA) / "repos" / f"{repo['id']}.git"
    work = Path(settings.DATA).parent / "work"
    git(Path(settings.DATA).parent, "init", "-b", "main", str(work))
    for name, text in payload["workflows"].items():
        target = work / ".github" / "workflows" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-m", "add race workflows")
    git(work, "push", str(bare), "HEAD:refs/heads/main")
    commit = git(work, "rev-parse", "HEAD")
    policies = {}
    for name in payload["workflows"]:
        approved = post(
            owner,
            f"/api/v1/repos/{repo['id']}/actions/approve",
            {
                "path": f".github/workflows/{name}",
                "ref": commit,
                "version": "0",
                "request_id": str(uuid4()),
            },
        )
        policies[name] = approved["id"]
    workers.enroll_pool(
        name="linux-default",
        labels=["ubuntu-latest"],
        eligible_repos=[repo["id"]],
        image_digest=IMAGE_DIGEST,
        enabled=True,
        memory_mib=4096,
        scratch_mib=16384,
        max_concurrent_jobs=4,
    )
    return {
        "db": str(settings.DATABASES["default"]["NAME"]),
        "repo_id": repo["id"],
        "commit": commit,
        "policies": policies,
    }


def role_dispatch(payload):
    """Dispatch a run and pause after its first real evaluation, just before `advance` reserves."""
    from hosting.actions import concurrency, graph

    real_evaluator, real_reserve = graph.run_evaluator, concurrency.reserve
    report = {"evaluations": 0, "reserves": []}

    def evaluator(request):
        result = real_evaluator(request)
        report["evaluations"] += 1
        if report["evaluations"] == 1:
            report["arrived_ns"], report["released_ns"] = rendezvous(
                "evaluated", payload["barrier_seconds"]
            )
        return result

    def reserve(attempt, job, spec, now=None):
        start = time.monotonic_ns()
        slot = real_reserve(attempt, job, spec, now)
        report["reserves"].append(
            {
                "level": "workflow" if job is None else "job",
                "status": slot.status,
                "group": slot.group,
                "start_ns": start,
                "end_ns": time.monotonic_ns(),
            }
        )
        return slot

    with (
        mock.patch.object(graph, "run_evaluator", evaluator),
        mock.patch.object(concurrency, "reserve", reserve),
    ):
        report["attempt_id"] = dispatch(payload)
    report["returned_ns"] = time.monotonic_ns()
    if "arrived_ns" not in report:
        raise BarrierError("the dispatch never evaluated its graph")
    return report


def role_hold(payload):
    """Dispatch the holder, run its job through cleanup proof, then race its completion."""
    from hosting.models import ActionJob

    attempt_id = dispatch(payload)
    sup = Supervisor(f"sup-hold-{payload['lane']}")
    scope = f"{payload['lane']}-holder"
    claimed = sup.poll(scope)
    if claimed is None or ActionJob.objects.get(pk=claimed["job_pk"]).attempt_id != attempt_id:
        raise AssertionError("the holder's job was not the claimable job")
    observe = sup.start(claimed, scope)
    status = ActionJob.objects.get(pk=claimed["job_pk"]).status
    if status != "cleaning":
        raise AssertionError(f"the holder's job is {status}, not cleaning")
    arrived, released = rendezvous("cleaned", payload["barrier_seconds"])
    start = time.monotonic_ns()
    observe("complete", {})
    return {
        "attempt_id": attempt_id,
        "job_pk": claimed["job_pk"],
        "arrived_ns": arrived,
        "released_ns": released,
        "start_ns": start,
        "returned_ns": time.monotonic_ns(),
    }


def role_drive(payload):
    """Claim and finish every claimable job; while each claim is active, poll once more."""
    from hosting.models import ActionJob

    sup = Supervisor(f"sup-drive-{payload['lane']}")
    claimed_attempts, concurrent = [], []
    for n in range(payload["max_claims"]):
        claimed = sup.poll(f"{payload['lane']}-c{n}")
        if claimed is None:
            break
        claimed_attempts.append(ActionJob.objects.get(pk=claimed["job_pk"]).attempt_id)
        other = sup.poll(f"{payload['lane']}-x{n}")
        concurrent.append(
            None if other is None else ActionJob.objects.get(pk=other["job_pk"]).attempt_id
        )
        sup.start(claimed, f"{payload['lane']}-c{n}")("complete", {})
    return {"claimed": claimed_attempts, "concurrent": concurrent}


ROLES = {"setup": role_setup, "dispatch": role_dispatch, "hold": role_hold, "drive": role_drive}


def main():
    role = ROLES[sys.argv[1]]
    payload = json.loads(sys.stdin.read())
    django.setup()
    try:
        report = role(payload)
    except BaseException:
        traceback.print_exc()
        sys.stderr.flush()
        # Skip interpreter teardown so a half-finished request cannot block the exit.
        os._exit(3)
    sys.stdout.write(json.dumps(report) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
