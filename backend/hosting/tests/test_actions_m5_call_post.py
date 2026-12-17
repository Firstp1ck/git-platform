"""M5 item 29: exactly one post hook after a failure inside a nested reusable call.

One dispatch on a live loopback server goes through approval, call flattening, the graph
scheduler, supervisor permits and the confined Linux executor. The failing job is
`outer/inner/work`, two local calls deep. Its first step is a reviewed Node action with a main and
a post entry, `fixtures/call_post_probe`, registered in the disposable database only; it is a local
test fixture, not upstream code. Main writes a workspace file and saves state, then exits 3. The
next ordinary step cannot run, a `failure()` step does, and the post hook must run once afterwards
and see main's state and file.

The evidence is independent of the logs: a trusted observer outside the sandbox records every
process launch and copies the workspace after each one and before removal, and the persisted rows
are read from the server's database. Expected values are written out below, never taken from the
run. Needs bwrap, a systemd user session and Node.js, like the other live tests.
"""

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from . import test_actions_m2 as m2
from . import test_actions_m5_shared_matrix as sm
from .base import git
from .test_reviews import key

if str(sm.REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(sm.REPO_ROOT))

from workers.actions import confinement  # noqa: E402
from workers.actions import executor as worker_executor  # noqa: E402
from workers.actions.client import SupervisorClient  # noqa: E402

PROBE_DIR = Path(__file__).resolve().parent / "fixtures" / "call_post_probe"
PROBE_REPO = "local-test/call-post-probe"
PROBE_COMMIT = "29" * 20
PROBE_REF = f"{PROBE_REPO}@{PROBE_COMMIT}"
TOKEN = "tok-29-nested"
RUN_DEADLINE_SECONDS = 240

CALLER = """name: Call post
on:
  workflow_dispatch:
jobs:
  prep:
    runs-on: ubuntu-latest
    outputs:
      token: ${{ steps.t.outputs.token }}
    steps:
      - id: t
        run: echo "token=__TOKEN__" >> "$GITHUB_OUTPUT"
  outer:
    needs: prep
    uses: ./.github/workflows/mid.yml
    with:
      token: ${{ needs.prep.outputs.token }}
  after:
    needs: outer
    if: always()
    runs-on: ubuntu-latest
    outputs:
      seen: ${{ steps.r.outputs.seen }}
    steps:
      - id: r
        run: echo "seen=${{ needs.outer.result }}" >> "$GITHUB_OUTPUT"
  dependent:
    needs: outer
    runs-on: ubuntu-latest
    steps:
      - run: echo dependent
""".replace("__TOKEN__", TOKEN)

MID = """name: Mid
on:
  workflow_call:
    inputs:
      token:
        type: string
        required: true
jobs:
  inner:
    uses: ./.github/workflows/leaf.yml
    with:
      token: ${{ inputs.token }}
"""

LEAF = """name: Leaf
on:
  workflow_call:
    inputs:
      token:
        type: string
        required: true
jobs:
  work:
    runs-on: ubuntu-latest
    steps:
      - name: Probe
        uses: __REF__
        with:
          token: ${{ inputs.token }}
      - name: Never
        run: echo never > probe/never
      - name: On failure
        if: failure()
        run: echo failure-step > probe/failure
""".replace("__REF__", PROBE_REF)

WORKFLOWS = {
    ".github/workflows/caller.yml": CALLER,
    ".github/workflows/mid.yml": MID,
    ".github/workflows/leaf.yml": LEAF,
}

# Hand-written expectations. Rows outside any call store the call path ".".
CLAIMED = ["prep", "outer/inner/work", "after"]
ROWS = {
    "prep": ("prep", ".", "succeeded", "success"),
    "outer/inner/work": ("work", "outer/inner", "failed", "failure"),
    "after": ("after", ".", "succeeded", "success"),
}
WORK_STEPS = [
    ("main", 1, "Probe", "failure", 3),
    ("main", 2, "Never", "skipped", None),
    ("main", 3, "On failure", "success", 0),
    ("post", 1, "Post Probe", "success", 0),
]
WORK_LAUNCHES = ["main.js", "run-3", "post.js"]
POST_LINE = f"state={TOKEN} main={TOKEN}\n".encode()


def probe_bundle():
    from hosting.actions import bundles

    files = {p.name: p.read_bytes() for p in sorted(PROBE_DIR.iterdir()) if p.is_file()}
    return bundles.pack_files_tar_gz(files, root_prefix="call-post-probe")


def check_work_job(record, steps):
    """Raise AssertionError unless the failing job's observed launches, workspace copies and
    persisted steps show main once, the skipped and `failure()` steps, then exactly one post hook
    that saw main's state and file."""
    assert record.get("launches") == WORK_LAUNCHES, record.get("launches")
    snaps = record.get("snapshots") or {}
    assert sorted(snaps) == ["01-main.js", "02-run-3", "03-post.js", "before-removal"], sorted(
        snaps
    )
    for label, snap in snaps.items():
        assert "error" not in snap, (label, snap)
    after_main, after_failure, final = (
        snaps["01-main.js"],
        snaps["02-run-3"],
        snaps["before-removal"],
    )
    assert after_main.get("probe/main") == f"{TOKEN}\n".encode(), after_main
    assert "probe/post" not in after_main and "probe/post" not in after_failure, "post ran early"
    assert after_failure.get("probe/failure") == b"failure-step\n", after_failure
    assert snaps["03-post.js"].get("probe/post") == POST_LINE, snaps["03-post.js"]
    # Post-produced bytes as they were just before the workspace was removed.
    assert final.get("probe/post") == POST_LINE, final.get("probe/post")
    assert final.get("probe/launches") == b"main\npost\n", final.get("probe/launches")
    assert "probe/never" not in final, "the step after the failure ran"
    assert [tuple(s) for s in steps] == WORK_STEPS, steps


class LaunchObserver(sm.ObservedWorkspace):
    """The shared-matrix observer, keyed by launch rather than step ordinal: a post hook restarts
    ordinals at 1, so each launch is named by its entry script (`main.js`, `post.js`) or `run-N`."""

    records = {}

    def run_shell_step(self, **kw):
        result = confinement.IsolatedJobWorkspace.run_shell_step(self, **kw)
        argv = kw.get("argv") or []
        launch = Path(argv[-1]).name if argv else f"run-{kw['ordinal']}"
        entry = type(self).records.setdefault(self.claim_id, {"launches": [], "snapshots": {}})
        entry["launches"].append(launch)
        self._record(f"{len(entry['launches']):02d}-{launch}")
        return result


_SEED_PY = r"""
import base64, json, sys
import django
django.setup()
from django.contrib.auth.models import User
from hosting.actions import bundles

args = json.loads(sys.stdin.read())
reviewer, _ = User.objects.get_or_create(username="synthetic-reviewer")
reviewer.set_unusable_password()
reviewer.save()
bundle = bundles.register_bundle(
    repository=args["repository"],
    requested_ref=args["commit"],
    ref_kind="commit",
    resolved_commit=args["commit"],
    archive_bytes=base64.b64decode(args["bundle"]),
    license_name="local test fixture",
    reviewed_by=reviewer,
)
print(json.dumps({"content_sha256": bundle.content_sha256}))
"""

_COLLECT_PY = r"""
import json, sys
import django
django.setup()
from hosting.models import ActionCallInstance, ActionRun, ActionStep, JobAttempt

args = json.loads(sys.stdin.read())
run = ActionRun.objects.get(pk=args["run_id"])
out = {"attempts": []}
for attempt in run.attempts.order_by("attempt_number"):
    jobs = {}
    for job in attempt.jobs.order_by("id"):
        output = getattr(job, "output", None)
        jobs[job.job_id + ("" if not job.matrix_key else "#" + job.matrix_key)] = {
            "pk": job.pk,
            "call_path": job.call_path,
            "name": (job.plan or {}).get("job_name"),
            "status": job.status,
            "conclusion": job.conclusion,
            "reason": job.reason,
            "reused_from": job.reused_from_id,
            "claims": list(JobAttempt.objects.filter(job=job).order_by("generation").values_list("generation", flat=True)),
            "outputs": output.outputs if output is not None else None,
            "inputs": (job.plan or {}).get("inputs"),
            "steps": [
                [s.phase, s.ordinal, s.name, s.conclusion, s.exit_code]
                for s in ActionStep.objects.filter(job=job).order_by("claim__generation", "phase", "ordinal")
            ],
        }
    calls = {
        c.call_path: [c.run, c.inputs, c.reason]
        for c in ActionCallInstance.objects.filter(attempt=attempt).order_by("call_path")
    }
    out["attempts"].append({"number": attempt.attempt_number, "status": attempt.status, "jobs": jobs, "calls": calls})
print(json.dumps(out))
"""


@unittest.skipUnless(
    os.path.exists(worker_executor.NODE_BIN), "Node.js is required for the probe action"
)
class NestedCallPostHookTests(m2.ActionsM2EndToEndLinuxSupervisorTests):
    """Requires bwrap and a systemd user session."""

    test_real_linux_supervisor_end_to_end_and_fresh_rerun_workspace = None
    _django = sm.SharedMatrixSchedulerArtifactTests._django

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gp-m5-post-")))
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="gp-m5-post-scratch-"))
        )
        os.chmod(self.scratch, 0o700)
        self.backend_dir = Path(__file__).resolve().parents[2]
        self.env = {
            **os.environ,
            "GIT_PLATFORM_DATA": str(self.root),
            "GIT_PLATFORM_ACTIONS_ENABLED": "1",
        }
        self.http = m2.build_opener(m2.ProxyHandler({}))
        self._manage("migrate", "--noinput")
        self._manage("create_user", "owner", "--password-stdin", stdin="owner-password-123\n")
        self.token = self._manage("issue_token", "owner")
        self._start_server()

        code, repo = self._post("/api/v1/repos", {"name": "call-post"})
        self.assertEqual(code, 200, repo)
        self.repo_id = repo["id"]
        self.actions_url = f"/api/v1/repos/{self.repo_id}/actions"
        self.measured_digest = confinement.measure_rootfs_digest()
        enrolled = json.loads(
            self._manage(
                "enroll_actions_pool",
                "linux-post",
                "--image-digest",
                self.measured_digest,
                "--labels",
                "ubuntu-latest",
                "--repos",
                str(self.repo_id),
                "--max-concurrent-jobs",
                "1",
                "--enable",
                "--supervisor",
                "sup-post",
                "--machine-id",
                "host-post",
            )
        )
        self.sup_token = enrolled["token"]

        self.bundle = probe_bundle()
        seeded = self._django(
            _SEED_PY,
            {
                "repository": PROBE_REPO,
                "commit": PROBE_COMMIT,
                "bundle": base64.b64encode(self.bundle).decode(),
            },
        )
        self.bundle_digest = sm.sha256(self.bundle)
        self.assertEqual(seeded["content_sha256"], self.bundle_digest)

        work_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(work_parent, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "work")
        work = work_parent / "work"
        for rel, text in WORKFLOWS.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        git(work, "add", "-A")
        git(work, "commit", "-m", "add nested call workflows")
        git(work, "push", "origin", "HEAD:refs/heads/main")

    def run_until_idle(self, run_id):
        enforcement = confinement.probe_enforcement(
            vcpus=sm.EXECUTOR_LIMITS["vcpus"],
            memory_mib=sm.EXECUTOR_LIMITS["memory_mib"],
            pids_max=sm.EXECUTOR_LIMITS["pids_max"],
            scratch_mib=sm.EXECUTOR_LIMITS["scratch_mib"],
            require_network_deny=True,
        )
        client = SupervisorClient(self.origin, self.sup_token)
        LaunchObserver.records = {}
        claimed, results = {}, {}

        def poll(scope):
            return client.poll(
                machine_id="host-post",
                scope_id=scope,
                image_digest=self.measured_digest,
                protocol_version=1,
                enforcement=enforcement,
            ).get("job")

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while len(claimed) < len(CLAIMED) and time.monotonic() < deadline:
            scope = f"scope-post-{len(claimed) + 1}-{key()[:6]}"
            job = poll(scope)
            if not job:
                time.sleep(0.2)
                continue
            plan = job["plan"]
            # A plan names its job within its own workflow; the display name carries the call path
            # (no job here sets `name:`), which gives the template key.
            template = plan["job_name"].replace(" / ", "/")
            self.assertNotIn(template, claimed, "a job was claimed twice")
            claimed[template] = job
            limited = {
                **job,
                "plan": {**plan, "limits": {**(plan.get("limits") or {}), **sm.EXECUTOR_LIMITS}},
            }
            results[template] = worker_executor.execute_claimed_job(
                client,
                claim_info=limited,
                machine_id="host-post",
                scope_id=scope,
                scratch_root=str(self.scratch),
                workspace_factory=LaunchObserver,
            )
        self.assertEqual(list(claimed), CLAIMED, "claim order or count differs before the deadline")
        later = poll(f"scope-post-later-{key()[:6]}")
        return claimed, results, later

    def test_one_post_hook_after_failure_two_calls_deep(self):
        code, policy = self._post(
            self.actions_url + "/approve",
            {
                "path": ".github/workflows/caller.yml",
                "ref": "main",
                "version": "0",
                "request_id": key(),
            },
        )
        self.assertEqual(code, 200, policy)
        pins = {
            p["requested_ref"]: p["content_sha256"]
            for p in policy.get("pins") or []
            if "@" in p["requested_ref"]
        }
        self.assertEqual(pins, {PROBE_REF: self.bundle_digest}, policy.get("pins"))
        code, run = self._post(
            f"{self.actions_url}/{policy['id']}/dispatch",
            {"ref": "main", "inputs": {}, "request_id": key()},
        )
        self.assertEqual(code, 200, run)
        run_id = run["id"]

        claimed, results, later = self.run_until_idle(run_id)
        self.assertIsNone(later, "nothing else may be claimable: `dependent` is skipped")
        self.assertEqual(
            {k: r["job_status"] for k, r in results.items()},
            {"prep": "succeeded", "outer/inner/work": "failed", "after": "succeeded"},
        )

        # The flattened plan carries the nested path, the inputs it received and the probe's bytes.
        work_plan = claimed["outer/inner/work"]["plan"]
        self.assertEqual(work_plan["job_name"], "outer / inner / work")
        self.assertEqual(work_plan["inputs"], {"token": TOKEN})
        self.assertEqual(
            work_plan["steps"][0]["resolved_action"]["content_sha256"], self.bundle_digest
        )
        self.assertEqual(claimed["after"]["plan"]["needs"]["outer"]["result"], "failure")

        # Observed launches: main once, the failure() step, then post once. `Never` never started.
        records = {
            job_id: LaunchObserver.records.get(job["claim_id"], {})
            for job_id, job in claimed.items()
        }
        self.assertEqual(records["prep"]["launches"], ["run-1"])
        self.assertEqual(records["after"]["launches"], ["run-1"])

        # Persisted rows agree, read from the server's database rather than the executor.
        db = self._django(_COLLECT_PY, {"run_id": run_id})
        self.assertEqual(len(db["attempts"]), 1)
        first = db["attempts"][0]
        self.assertEqual(first["status"], "failed")
        jobs = first["jobs"]
        self.assertEqual(set(jobs), {"prep", "outer/inner/work", "after", "dependent"})
        for job_id, (_, call_path, status, conclusion) in ROWS.items():
            row = jobs[job_id]
            self.assertEqual(
                (row["call_path"], row["status"], row["conclusion"]),
                (call_path, status, conclusion),
                job_id,
            )
            self.assertEqual(row["claims"], [1], f"{job_id} ran more than once")
        self.assertEqual(
            (jobs["dependent"]["status"], jobs["dependent"]["claims"]), ("skipped", [])
        )
        check_work_job(records["outer/inner/work"], jobs["outer/inner/work"]["steps"])
        self.assertEqual(jobs["after"]["outputs"], {"seen": "failure"})
        self.assertEqual(
            first["calls"],
            {
                "outer": [True, {"token": TOKEN}, "running"],
                "outer/inner": [True, {"token": TOKEN}, "running"],
            },
        )

        code, detail = self._get(f"{self.actions_url}/runs/{run_id}")
        self.assertEqual((code, detail["status"]), (200, "failed"))
        # Every workspace and scratch directory went with its job.
        self.assertEqual(sorted(p.name for p in self.scratch.iterdir()), [])

        # A failed rerun against a hand-written list: `prep` is reused, the failed member reruns and
        # re-enters both calls; `after` and `dependent` wait for the call to settle again.
        code, rerun = self._post(
            f"{self.actions_url}/runs/{run_id}/rerun", {"request_id": key(), "failed": True}
        )
        self.assertEqual(code, 200, rerun)
        second = self._django(_COLLECT_PY, {"run_id": run_id})["attempts"][1]
        self.assertEqual(
            {job_id: (row["status"], row["reused_from"]) for job_id, row in second["jobs"].items()},
            {"prep": ("succeeded", jobs["prep"]["pk"]), "outer/inner/work": ("waiting", None)},
        )
        self.assertEqual(second["jobs"]["outer/inner/work"]["inputs"], {"token": TOKEN})
        self.assertEqual(set(second["calls"]), {"outer", "outer/inner"})


class WorkJobEvidenceControls(unittest.TestCase):
    """`check_work_job` refuses altered evidence. The record is built from the expectations above to
    exercise the check only; it is not run evidence."""

    @staticmethod
    def record():
        main = {"probe/launches": b"main\n", "probe/main": f"{TOKEN}\n".encode()}
        failure = {**main, "probe/failure": b"failure-step\n"}
        post = {**failure, "probe/launches": b"main\npost\n", "probe/post": POST_LINE}
        return {
            "launches": list(WORK_LAUNCHES),
            "snapshots": {
                "01-main.js": main,
                "02-run-3": failure,
                "03-post.js": post,
                "before-removal": dict(post),
            },
        }, [list(s) for s in WORK_STEPS]

    def refused(self, change):
        record, steps = self.record()
        change(record, steps)
        with self.assertRaises(AssertionError):
            check_work_job(record, steps)

    def test_the_unaltered_record_passes(self):
        check_work_job(*self.record())

    def test_double_or_missing_post_is_refused(self):
        def second_launch(r, _s):
            r["launches"].append("post.js")

        def second_line(r, _s):
            r["snapshots"]["before-removal"]["probe/post"] = POST_LINE * 2

        def second_row(_r, s):
            s.append(["post", 2, "Post Probe", "success", 0])

        def no_post(r, s):
            r["launches"].remove("post.js")
            del r["snapshots"]["03-post.js"]
            del r["snapshots"]["before-removal"]["probe/post"]
            s.pop()

        for change in (second_launch, second_line, second_row, no_post):
            with self.subTest(change.__name__):
                self.refused(change)

    def test_order_state_and_skips_are_checked(self):
        def post_first(r, _s):
            r["launches"] = ["main.js", "post.js", "run-3"]

        def post_before_failure_step(r, _s):
            r["snapshots"]["02-run-3"]["probe/post"] = POST_LINE

        def lost_state(r, _s):
            r["snapshots"]["before-removal"]["probe/post"] = f"state= main={TOKEN}\n".encode()

        def never_ran(r, _s):
            r["snapshots"]["before-removal"]["probe/never"] = b"never\n"

        def main_succeeded(_r, s):
            s[0] = ["main", 1, "Probe", "success", 0]

        def snapshot_failed(r, _s):
            r["snapshots"]["before-removal"] = {"error": "OSError"}

        for change in (
            post_first,
            post_before_failure_step,
            lost_state,
            never_ran,
            main_succeeded,
            snapshot_failed,
        ):
            with self.subTest(change.__name__):
                self.refused(change)
