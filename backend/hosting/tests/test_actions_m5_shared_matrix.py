"""M5 item 28: the unchanged shared-matrix workflow through the production scheduler and M6 artifacts.

One dispatch of the frozen `shared-matrix.yml` runs on a live loopback server: approval, the graph
scheduler, supervisor permits, the confined executor, step results and the artifact v4 service.
The executor runs every job in its sandbox; nothing here completes a job on its behalf.

The workflow names `actions/upload-artifact@v4` and `actions/download-artifact@v5`. They run as two
local test doubles from `fixtures/local_artifact_doubles`, registered as reviewed bundles in the
disposable database only. They are not upstream code. The validator binds each reference to the
commit in its compatibility manifest, so the registry rows carry that commit as their pin while
holding the doubles' bytes; the checks below assert those digests to show which bytes ran.

A trusted observer outside the sandbox reads the job workspace after every step and before it is
removed. The checks compare those bytes, the archives the doubles sent and received, and the stored
artifact with the colors recorded in `tests/actions/spike/expected/shared-matrix.json`. Expected
values never come from the scheduler, the logs or the observed bytes.

This is a production integration check, not an M0 trial and not certification of any upstream
action version. It needs bwrap, a systemd user session and Node.js, like the other live tests.
"""

import base64
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from . import test_actions_m2 as m2
from .base import git
from .test_reviews import key

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import confinement  # noqa: E402
from workers.actions import executor as worker_executor  # noqa: E402
from workers.actions.client import SupervisorClient  # noqa: E402

SPIKE = REPO_ROOT / "tests" / "actions" / "spike"
WORKFLOW_FILE = SPIKE / "repos" / "shared-matrix" / ".github" / "workflows" / "shared-matrix.yml"
WORKFLOW_PATH = ".github/workflows/shared-matrix.yml"
WORKFLOW_SHA256 = "a0b177b86ecd6c8ad7bea1f233423c4fee22d7727ad6575b81d7e1dba6d695a5"
EXPECTED_FILE = SPIKE / "expected" / "shared-matrix.json"
DOUBLES = Path(__file__).resolve().parent / "fixtures" / "local_artifact_doubles"

# The reference each double answers for, as the unchanged workflow writes it.
DOUBLE_REFS = {"upload": "actions/upload-artifact@v4", "download": "actions/download-artifact@v5"}
COPY_DIR = ".local-test-double"

# Small executor limits keep the seven live jobs cheap on a shared host. Limits play no part in
# scheduling or transfers.
EXECUTOR_LIMITS = {
    "vcpus": 1,
    "memory_mib": 512,
    "pids_max": 128,
    "scratch_mib": 16,
    "setup_timeout_seconds": 60,
    "job_timeout_seconds": 120,
    "cleanup_timeout_seconds": 60,
}
RUN_DEADLINE_SECONDS = 420
SNAPSHOT_LIMIT_BYTES = 1024 * 1024


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def double_bundle(kind):
    """The `.tar.gz` bundle of one local double, built from the fixture files as they are."""
    from hosting.actions import bundles

    root = DOUBLES / kind
    files = {p.name: p.read_bytes() for p in sorted(root.iterdir()) if p.is_file()}
    return bundles.pack_files_tar_gz(files, root_prefix=f"local-test-double-{kind}")


def zip_entries(data):
    """{name: bytes} of a ZIP archive read with Python's own reader, never the doubles' code."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["color"], (
            "sent archive entries must be exactly one color file"
        )
        return {"color": archive.read("color")}


def load_expected():
    """Expected graph and bytes from the frozen fixture. Each recorded digest is checked against its
    own text first, so a damaged fixture fails here rather than agreeing with a damaged run."""
    raw = json.loads(EXPECTED_FILE.read_text(encoding="utf-8"))
    assert raw["workflow"]["sha256"] == WORKFLOW_SHA256, "fixture names another workflow"

    def blob(record):
        data = record["text"].encode("utf-8")
        assert (len(data), sha256(data)) == (record["size"], record["sha256"]), (
            "fixture digest mismatch"
        )
        return data

    graph = raw["full_graph"]
    cells = {}
    for key_, cell in graph["cells"].items():
        cells[key_] = {
            "job": cell["job"],
            "matrix": cell["matrix"],
            "steps": [(s["ordinal"], s["name"], s["kind"]) for s in cell["steps"]],
            "workspace": {name: blob(rec) for name, rec in cell["workspace_after"].items()},
            "artifact": (
                {
                    "name": cell["artifact"]["name"],
                    "entries": {n: blob(rec) for n, rec in cell["artifact"]["entries"].items()},
                }
                if "artifact" in cell
                else None
            ),
        }
    parse = raw["parse"]["jobs"]
    return {
        "jobs": list(graph["jobs"]),
        "job_count": graph["job_count"],
        "cells": cells,
        "defining": {
            "job": "define-matrix",
            "steps": [(1, s["name"], s["kind"]) for s in parse["define-matrix"]["steps"]],
            "outputs": {
                k: blob(v).decode() for k, v in raw["recorded_outputs"]["define-matrix"].items()
            },
        },
        "needs": {job: list(spec["needs"]) for job, spec in parse.items()},
        "matrix": raw["matrix_expansion"],
    }


def cell_key(job_id, matrix):
    if not matrix:
        return job_id
    return job_id + "/" + ",".join(f"{k}={v}" for k, v in sorted(matrix.items()))


# --- Evidence checks -------------------------------------------------------------------------------
# Plain functions over one evidence record, so the negative controls below can feed them altered
# records. Each raises AssertionError naming what differs.


def check_graph(evidence, expected):
    """Seven jobs once each, the intended cells and steps, bindings and dependency order."""
    jobs = {j["key"]: j for j in evidence["jobs"]}
    assert len(evidence["jobs"]) == expected["job_count"], (
        f"{len(evidence['jobs'])} jobs, not {expected['job_count']}"
    )
    assert sorted(jobs) == sorted(expected["jobs"]), f"cells {sorted(jobs)}"
    assert evidence["later_poll"] is None, "a later poll offered another job"
    assert evidence["runs_in_repository"] == 1, "the repository holds another run"

    for key_, job in jobs.items():
        assert (job["status"], job["conclusion"]) == ("succeeded", "success"), (
            f"{key_} ended {job['status']}"
        )
        assert job["claims"] == [1], f"{key_} claim generations {job['claims']}"
        want = expected["defining"] if key_ == "define-matrix" else expected["cells"][key_]
        assert job["job_id"] == want["job"], f"{key_} is job {job['job_id']}"
        assert job["matrix"] == want.get("matrix", {}), f"{key_} matrix {job['matrix']}"
        assert job["plan_matrix"] == want.get("matrix", {}), (
            f"{key_} plan matrix {job['plan_matrix']}"
        )
        names = [(o, n) for o, n, _kind in want["steps"]]
        assert [(s["ordinal"], s["name"]) for s in job["steps"]] == names, (
            f"{key_} steps {job['steps']}"
        )
        for step in job["steps"]:
            assert (step["phase"], step["conclusion"], step["exit_code"]) == (
                "main",
                "success",
                0,
            ), f"{key_} {step}"
        # One sandbox launch per intended step, in order: no retries, no extra phases.
        assert job["launches"] == [o for o, _n, _k in want["steps"]], (
            f"{key_} launches {job['launches']}"
        )
        assert sorted(job["needs"]) == sorted(expected["needs"][job["job_id"]]), (
            f"{key_} needs {sorted(job['needs'])}"
        )
        for need, bound in job["needs"].items():
            assert bound.get("result") == "success", f"{key_} sees {need} as {bound.get('result')}"
        if "define-matrix" in job["needs"]:
            got = job["needs"]["define-matrix"].get("outputs")
            assert got == expected["defining"]["outputs"], f"{key_} received outputs {got}"

    assert jobs["define-matrix"]["outputs"] == expected["defining"]["outputs"], (
        "defining job outputs differ"
    )
    for job_id, cells in expected["matrix"].items():
        got = [jobs[cell_key(job_id, m)]["matrix"] for m in cells]
        assert got == cells, f"{job_id} expanded to {got}"

    order = evidence["claim_order"]
    assert sorted(order) == sorted(expected["jobs"]) and len(set(order)) == len(order), (
        f"claims {order}"
    )
    producers = [k for k in expected["jobs"] if k.startswith("produce-artifacts/")]
    consumers = [k for k in expected["jobs"] if k.startswith("consume-artifacts/")]
    assert order[0] == "define-matrix", f"first claim {order[0]}"
    assert sorted(order[1:4]) == sorted(producers), f"claims 2-4 {order[1:4]}"
    assert sorted(order[4:]) == sorted(consumers), f"claims 5-7 {order[4:]}"
    define_done = jobs["define-matrix"]["finished_at"]
    last_producer = max(jobs[k]["finished_at"] for k in producers)
    for k in producers:
        assert jobs[k]["started_at"] >= define_done, f"{k} started before define-matrix finished"
    for k in consumers:
        assert jobs[k]["started_at"] >= last_producer, f"{k} started before every producer finished"
    # What the server showed each time a consumer was claimed: every producer already succeeded.
    for k in consumers:
        assert k in evidence["seen_at_claim"], f"missing producer states at {k} claim"
        seen = evidence["seen_at_claim"][k]
        states = {p: seen.get(p) for p in producers}
        assert all(s == "succeeded" for s in states.values()), (
            f"{k} was claimed while producers were {states}"
        )


def check_transfers(evidence, expected):
    """Producer workspace, sent archive, stored artifact, received archive and consumer workspace."""
    jobs = {j["key"]: j for j in evidence["jobs"]}
    artifacts = evidence["artifacts"]
    producers = {k: c for k, c in expected["cells"].items() if c["artifact"] is not None}
    want_names = sorted(c["artifact"]["name"] for c in producers.values())
    assert sorted(a["name"] for a in artifacts) == want_names, (
        f"artifacts {[a['name'] for a in artifacts]}"
    )
    assert len({a["id"] for a in artifacts}) == len(artifacts), "artifact IDs repeat"
    assert len({a["sha256"] for a in artifacts}) == len(artifacts), "artifact digests repeat"
    by_name = {a["name"]: a for a in artifacts}

    for key_, cell in producers.items():
        name, color = cell["artifact"]["name"], cell["matrix"]["color"]
        want_file = cell["workspace"]["color"]
        workspace = evidence["workspaces"][key_]
        # The step that defines the color writes it before the upload double runs.
        assert workspace["after-step-1"] == {"color": want_file}, f"{key_} workspace after step 1"
        final = workspace["before-removal"]
        assert sorted(final) == sorted(["color", f"{COPY_DIR}/upload.zip"]), (
            f"{key_} workspace holds {sorted(final)}"
        )
        assert final["color"] == want_file and sha256(final["color"]) == sha256(want_file), (
            f"{key_} color bytes"
        )
        sent = final[f"{COPY_DIR}/upload.zip"]
        assert zip_entries(sent) == cell["artifact"]["entries"], f"{key_} sent archive entries"

        row = by_name[name]
        assert row["job_key"] == key_, f"artifact {name} belongs to {row['job_key']}"
        assert row["purged"] is False and row["state"] == "finalized", (
            f"artifact {name} state {row['state']}"
        )
        stored = row["stored"]
        assert sha256(stored) == row["sha256"] and len(stored) == row["size"], (
            f"stored {name} differs from its row"
        )
        assert stored == sent and sha256(sent) == row["sha256"], (
            f"stored {name} differs from the sent archive"
        )
        assert zip_entries(stored) == {"color": want_file}, f"stored {name} entries"
        assert row["reported_digest"] == f"sha256:{row['sha256']}", (
            f"upload step reported {row['reported_digest']}"
        )
        assert row["reported_id"] == str(row["id"]), (
            f"upload step reported artifact {row['reported_id']}"
        )
        assert (
            row["granted_from"]
            <= row["created_at"]
            <= row["closed_at"]
            <= jobs[key_]["finished_at"]
        ), f"upload of {name} ran outside its producer's permit"

        consumer = f"consume-artifacts/color={color}"
        got = evidence["workspaces"][consumer]["before-removal"]
        assert sorted(got) == sorted(["color", f"{COPY_DIR}/download.zip"]), (
            f"{consumer} workspace holds {sorted(got)}"
        )
        want_consumed = expected["cells"][consumer]["workspace"]["color"]
        assert got["color"] == want_consumed and sha256(got["color"]) == sha256(want_consumed), (
            f"{consumer} color"
        )
        received = got[f"{COPY_DIR}/download.zip"]
        assert received == stored and sha256(received) == row["sha256"], (
            f"{consumer} received another archive"
        )
        assert evidence["workspaces"][consumer]["after-step-1"] == got, (
            f"{consumer} workspace changed after step 1"
        )


def evidence_summary(evidence, double_digests):
    """Record which local fixtures ran, without file bodies, tokens or log text."""

    def files(snapshot):
        if "error" in snapshot:
            return snapshot
        return {
            k: None if v is None else {"size": len(v), "sha256": sha256(v)}
            for k, v in snapshot.items()
        }

    return {
        "workflow_sha256": WORKFLOW_SHA256,
        "upstream_actions_executed": False,
        "local_test_double_sha256": {
            ref: double_digests[kind] for kind, ref in DOUBLE_REFS.items()
        },
        "claim_order": evidence["claim_order"],
        "later_poll": evidence["later_poll"] is not None,
        "runs_in_repository": evidence["runs_in_repository"],
        "jobs": {
            j["key"]: {
                "job_id": j["job_id"],
                "matrix": j["matrix"],
                "status": j["status"],
                "claims": j["claims"],
                "launches": j["launches"],
                "started_at": j["started_at"],
                "finished_at": j["finished_at"],
                "needs": sorted(j["needs"]),
                "outputs": j["outputs"],
                "steps": [
                    (s["ordinal"], s["name"], s["conclusion"], s["exit_code"]) for s in j["steps"]
                ],
                "workspace": {
                    label: files(snap)
                    for label, snap in evidence["workspaces"].get(j["key"], {}).items()
                },
            }
            for j in evidence["jobs"]
        },
        "artifacts": [
            {
                k: a[k]
                for k in (
                    "id",
                    "name",
                    "job_key",
                    "sha256",
                    "size",
                    "state",
                    "created_at",
                    "closed_at",
                    "granted_from",
                )
            }
            | {"stored_sha256": sha256(a["stored"])}
            for a in evidence["artifacts"]
        ],
    }


def check_evidence(evidence, expected):
    check_graph(evidence, expected)
    check_transfers(evidence, expected)


# --- Live run --------------------------------------------------------------------------------------

_NS_SNAPSHOT_PY = r"""
import base64, json, os, stat, sys
root, limit = sys.argv[1], int(sys.argv[2])
files, total = {}, 0
def walk(dir_fd, prefix):
    global total
    for name in sorted(os.listdir(dir_fd)):
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        rel = prefix + name
        if stat.S_ISDIR(info.st_mode):
            sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                walk(sub, rel + "/")
            finally:
                os.close(sub)
        elif stat.S_ISREG(info.st_mode):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as stream:
                data = stream.read(limit + 1)
            total += len(data)
            if total > limit:
                sys.exit(4)
            files[rel] = base64.b64encode(data).decode()
        else:
            files[rel] = None
walk(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW), "")
sys.stdout.write(json.dumps(files))
"""


class ObservedWorkspace(confinement.IsolatedJobWorkspace):
    """The production workspace, plus a host-side reader that enters the job's mount namespace and
    copies every workspace file after each step and once more before teardown removes it.

    A symlink or special file is recorded as None and never followed. The record goes to
    `ObservedWorkspace.records[claim_id]`, which the test resets before each job."""

    records = {}

    def _record(self, label):
        entry = type(self).records.setdefault(self.claim_id, {"launches": [], "snapshots": {}})
        try:
            entry["snapshots"][label] = self._snapshot()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # A missing snapshot fails the evidence checks; it must not stop the job's teardown.
            entry["snapshots"][label] = {"error": type(exc).__name__}

    def _snapshot(self):
        holder = self._holder_proc
        if holder is None or holder.poll() is not None:
            raise OSError("workspace holder is gone")
        res = subprocess.run(
            [
                confinement.NSENTER_BIN,
                "--preserve-credentials",
                "--user",
                "--mount",
                "-t",
                str(holder.pid),
                sys.executable,
                "-I",
                "-c",
                _NS_SNAPSHOT_PY,
                str(self.workspace_dir),
                str(SNAPSHOT_LIMIT_BYTES),
            ],
            capture_output=True,
            timeout=20,
            check=False,
        )
        if res.returncode != 0:
            raise OSError(f"snapshot exited {res.returncode}")
        files = json.loads(res.stdout)
        return {k: (None if v is None else base64.b64decode(v)) for k, v in files.items()}

    def run_shell_step(self, **kw):
        result = super().run_shell_step(**kw)
        type(self).records.setdefault(self.claim_id, {"launches": [], "snapshots": {}})[
            "launches"
        ].append(kw["ordinal"])
        self._record(f"after-step-{kw['ordinal']}")
        return result

    def teardown(self, **kw):
        self._record("before-removal")
        return super().teardown(**kw)


class RecordingClient(SupervisorClient):
    """The real HTTP supervisor client; keeps each permit's runtime token so the test can show the
    grant is refused once its job has ended. Tokens stay in memory and are never printed."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.runtime_tokens = {}

    def request_permit(self, claim_id, **kw):
        permit = super().request_permit(claim_id, **kw)
        self.runtime_tokens[claim_id] = (permit.get("grants") or {}).get("runtime_token") or ""
        return permit


_SEED_PY = r"""
import base64, json, sys
import django
django.setup()
from django.contrib.auth.models import User
from hosting.actions import bundles, manifest

args = json.loads(sys.stdin.read())
reviewer, _ = User.objects.get_or_create(username="synthetic-reviewer")
reviewer.set_unusable_password()
reviewer.save()
pins = {p["ref"]: p for p in manifest.REVIEWED_ACTION_PINS}
out = {}
for kind, ref in args["refs"].items():
    repository, requested = ref.split("@", 1)
    bundle = bundles.register_bundle(
        repository=repository,
        requested_ref=requested,
        ref_kind="tag",
        resolved_commit=pins[ref]["commit"],
        archive_bytes=base64.b64decode(args["bundles"][kind]),
        license_name="local test double",
        reviewed_by=reviewer,
    )
    out[kind] = {"content_sha256": bundle.content_sha256, "commit": bundle.resolved_commit}
print(json.dumps(out))
"""

_COLLECT_PY = r"""
import base64, json, sys
import django
django.setup()
from hosting import artifact_store
from hosting.models import ActionRun, ActionStep, JobAttempt, RunArtifact

args = json.loads(sys.stdin.read())
run = ActionRun.objects.get(pk=args["run_id"])
attempts = list(run.attempts.all())
assert len(attempts) == 1, len(attempts)
def ts(value):
    return value.timestamp() if value is not None else None
jobs = []
for job in attempts[0].jobs.order_by("id"):
    claims = list(JobAttempt.objects.filter(job=job).order_by("generation"))
    steps = ActionStep.objects.filter(job=job).order_by("claim__generation", "phase", "ordinal")
    output = getattr(job, "output", None)
    jobs.append({
        "pk": job.pk,
        "job_id": job.job_id,
        "matrix_key": job.matrix_key,
        "plan_matrix": (job.plan or {}).get("matrix") or {},
        "status": job.status,
        "conclusion": job.conclusion,
        "started_at": ts(job.started_at),
        "finished_at": ts(job.finished_at),
        "claims": [c.generation for c in claims],
        "claim_ids": [c.claim_id for c in claims],
        "permit_issued_at": [ts(c.permit_issued_at) for c in claims],
        "outputs": output.outputs if output is not None else None,
        "steps": [
            {"phase": s.phase, "ordinal": s.ordinal, "name": s.name, "conclusion": s.conclusion,
             "exit_code": s.exit_code, "outputs": {k: v for k, v in (s.outputs or {}).items() if not k.startswith("_")}}
            for s in steps
        ],
    })
artifacts = []
for row in RunArtifact.objects.filter(reservation__job__attempt__run=run).select_related("reservation").order_by("id"):
    res = row.reservation
    artifacts.append({
        "id": row.pk,
        "name": row.filename,
        "sha256": row.sha256,
        "size": row.size,
        "purged": row.purged,
        "job_pk": res.job_id,
        "state": res.state,
        "created_at": ts(res.created_at),
        "closed_at": ts(res.closed_at),
        "stored": base64.b64encode(artifact_store.content(row)).decode(),
    })
print(json.dumps({"jobs": jobs, "artifacts": artifacts, "runs": ActionRun.objects.filter(repo=run.repo).count()}))
"""


@unittest.skipUnless(
    os.path.exists(worker_executor.NODE_BIN), "Node.js is required for the local doubles"
)
class SharedMatrixSchedulerArtifactTests(m2.ActionsM2EndToEndLinuxSupervisorTests):
    """One live dispatch of the unchanged shared matrix. Requires bwrap and a systemd user session."""

    # The inherited M2 scenario already runs in its own module; this class reuses its server helpers.
    test_real_linux_supervisor_end_to_end_and_fresh_rerun_workspace = None

    def setUp(self):
        self.expected = load_expected()
        workflow = WORKFLOW_FILE.read_bytes()
        self.assertEqual(sha256(workflow), WORKFLOW_SHA256, "the frozen workflow changed")

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gp-m5-matrix-")))
        self.scratch = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="gp-m5-matrix-scratch-"))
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

        code, repo = self._post("/api/v1/repos", {"name": "shared-matrix"})
        self.assertEqual(code, 200, repo)
        self.repo_id = repo["id"]
        self.actions_url = f"/api/v1/repos/{self.repo_id}/actions"

        self.measured_digest = confinement.measure_rootfs_digest()
        enrolled = json.loads(
            self._manage(
                "enroll_actions_pool",
                "linux-matrix",
                "--image-digest",
                self.measured_digest,
                "--labels",
                "ubuntu-latest",
                "--repos",
                str(self.repo_id),
                "--egress-policy",
                "gateway_only",
                "--max-concurrent-jobs",
                "1",
                "--enable",
                "--supervisor",
                "sup-matrix",
                "--machine-id",
                "host-matrix",
            )
        )
        self.sup_token = enrolled["token"]

        # Reviewed bundles exist before approval, so approval binds their digests.
        self.bundles = {kind: double_bundle(kind) for kind in DOUBLE_REFS}
        seeded = self._django(
            _SEED_PY,
            {
                "refs": DOUBLE_REFS,
                "bundles": {k: base64.b64encode(v).decode() for k, v in self.bundles.items()},
            },
        )
        self.bundle_digests = {kind: sha256(data) for kind, data in self.bundles.items()}
        self.assertEqual(
            {kind: row["content_sha256"] for kind, row in seeded.items()}, self.bundle_digests
        )

        work_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(work_parent, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "work")
        work = work_parent / "work"
        (work / WORKFLOW_PATH).parent.mkdir(parents=True)
        (work / WORKFLOW_PATH).write_bytes(workflow)
        git(work, "add", "-A")
        git(work, "commit", "-m", "add the unchanged shared matrix workflow")
        git(work, "push", "origin", "HEAD:refs/heads/main")
        # The pushed blob is the frozen file byte for byte.
        self.assertEqual(
            git(work, "rev-parse", f"HEAD:{WORKFLOW_PATH}"),
            git(work, "hash-object", str(WORKFLOW_FILE)),
        )

    def _django(self, code, payload):
        """Run `code` with Django set up against the live server's data; return its JSON line."""
        result = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=self.backend_dir,
            env={**self.env, "DJANGO_SETTINGS_MODULE": "hosting.settings"},
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return json.loads(result.stdout.strip().splitlines()[-1])

    def _rpc_status(self, token, method, body):
        req = Request(
            self.origin + f"/twirp/github.actions.results.api.v1.ArtifactService/{method}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with self.http.open(req, timeout=20) as resp:
                return resp.status
        except HTTPError as err:
            return err.code

    def _job_states(self, run_id):
        code, detail = self._get(f"{self.actions_url}/runs/{run_id}")
        self.assertEqual(code, 200, detail)
        return {
            cell_key(j["job_id"], self._matrix_by_pk.get(j["id"], {})): j["status"]
            for j in detail["latest_attempt"]["jobs"]
        }, detail

    def run_shared_matrix(self):
        code, policy = self._post(
            self.actions_url + "/approve",
            {"path": WORKFLOW_PATH, "ref": "main", "version": "0", "request_id": key()},
        )
        self.assertEqual(code, 200, policy)
        self.approval = policy
        code, run = self._post(
            f"{self.actions_url}/{policy['id']}/dispatch",
            {"ref": "main", "inputs": {}, "request_id": key()},
        )
        self.assertEqual(code, 200, run)
        run_id = run["id"]

        enforcement = confinement.probe_enforcement(
            vcpus=EXECUTOR_LIMITS["vcpus"],
            memory_mib=EXECUTOR_LIMITS["memory_mib"],
            pids_max=EXECUTOR_LIMITS["pids_max"],
            scratch_mib=EXECUTOR_LIMITS["scratch_mib"],
            require_network_deny=True,
        )
        client = RecordingClient(self.origin, self.sup_token)
        ObservedWorkspace.records = {}
        self._matrix_by_pk = {}
        claimed, order, seen_at_claim, results = {}, [], {}, {}
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while len(order) < self.expected["job_count"] and time.monotonic() < deadline:
            scope = f"scope-matrix-{len(order) + 1}-{key()[:6]}"
            polled = client.poll(
                machine_id="host-matrix",
                scope_id=scope,
                image_digest=self.measured_digest,
                protocol_version=1,
                enforcement=enforcement,
            )
            job = polled.get("job")
            if not job:
                time.sleep(0.2)
                continue
            plan = job["plan"]
            self._matrix_by_pk[job["job_pk"]] = dict(plan.get("matrix") or {})
            cell = cell_key(plan["job_id"], plan.get("matrix") or {})
            seen_at_claim[cell], _ = self._job_states(run_id)
            order.append(cell)
            claimed[cell] = job
            limited = {
                **job,
                "plan": {**plan, "limits": {**(plan.get("limits") or {}), **EXECUTOR_LIMITS}},
            }
            results[cell] = worker_executor.execute_claimed_job(
                client,
                claim_info=limited,
                machine_id="host-matrix",
                scope_id=scope,
                scratch_root=str(self.scratch),
                workspace_factory=ObservedWorkspace,
            )
        self.assertEqual(
            len(order), self.expected["job_count"], f"claimed only {order} before the deadline"
        )
        later = client.poll(
            machine_id="host-matrix",
            scope_id=f"scope-matrix-later-{key()[:6]}",
            image_digest=self.measured_digest,
            protocol_version=1,
            enforcement=enforcement,
        )
        return run_id, client, claimed, order, seen_at_claim, results, later.get("job")

    def build_evidence(self, run_id, claimed, order, seen_at_claim, later):
        db = self._django(_COLLECT_PY, {"run_id": run_id})
        by_pk = {j["pk"]: j for j in db["jobs"]}
        jobs, key_by_pk = [], {}
        for cell, job in claimed.items():
            row = by_pk[job["job_pk"]]
            record = ObservedWorkspace.records.get(
                job["claim_id"], {"launches": [], "snapshots": {}}
            )
            key_by_pk[row["pk"]] = cell
            jobs.append(
                {
                    "key": cell,
                    "job_id": row["job_id"],
                    "matrix": dict(job["plan"].get("matrix") or {}),
                    "plan_matrix": row["plan_matrix"],
                    "status": row["status"],
                    "conclusion": row["conclusion"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "claims": row["claims"],
                    "steps": row["steps"],
                    "launches": record["launches"],
                    "needs": dict(job["plan"].get("needs") or {}),
                    "outputs": row["outputs"],
                    "permit_issued_at": row["permit_issued_at"][0],
                    "snapshots": record["snapshots"],
                }
            )
        # Rows the test never claimed still count against the seven.
        for row in db["jobs"]:
            if row["pk"] not in key_by_pk:
                jobs.append(
                    {
                        "key": f"unclaimed:{row['pk']}",
                        **row,
                        "matrix": row["plan_matrix"],
                        "launches": [],
                        "needs": {},
                    }
                )
        by_key = {j["key"]: j for j in jobs}
        artifacts = []
        for row in db["artifacts"]:
            owner = key_by_pk.get(row["job_pk"], f"job:{row['job_pk']}")
            upload_step = next(
                (s for s in by_key.get(owner, {}).get("steps", []) if s["ordinal"] == 2), {}
            )
            artifacts.append(
                {
                    **row,
                    "stored": base64.b64decode(row["stored"]),
                    "job_key": owner,
                    "granted_from": by_key.get(owner, {}).get("permit_issued_at"),
                    "reported_id": upload_step.get("outputs", {}).get("artifact-id"),
                    "reported_digest": upload_step.get("outputs", {}).get("artifact-digest"),
                }
            )
        return {
            "jobs": jobs,
            "claim_order": order,
            "seen_at_claim": seen_at_claim,
            "later_poll": later,
            "runs_in_repository": db["runs"],
            "artifacts": artifacts,
            "workspaces": {j["key"]: j.get("snapshots", {}) for j in jobs},
        }

    def test_the_unchanged_shared_matrix_runs_seven_jobs_and_moves_each_color_once(self):
        run_id, client, claimed, order, seen_at_claim, results, later = self.run_shared_matrix()
        self.assertEqual(
            {cell: r["job_status"] for cell, r in results.items()},
            dict.fromkeys(self.expected["jobs"], "succeeded"),
        )

        # Approval bound the two references to the doubles' bytes, not to anything fetched.
        pins = self.approval.get("pins") or []
        remote = {
            p["requested_ref"]: p["content_sha256"] for p in pins if "@" in p["requested_ref"]
        }
        self.assertEqual(
            remote, {ref: self.bundle_digests[kind] for kind, ref in DOUBLE_REFS.items()}, pins
        )
        for kind, ref in DOUBLE_REFS.items():
            used = {
                s["resolved_action"]["content_sha256"]
                for job in claimed.values()
                for s in job["plan"]["steps"]
                if s.get("uses") == ref
            }
            self.assertEqual(used, {self.bundle_digests[kind]}, f"{ref} ran other bytes")

        evidence = self.build_evidence(run_id, claimed, order, seen_at_claim, later)
        check_evidence(evidence, self.expected)

        code, detail = self._get(f"{self.actions_url}/runs/{run_id}")
        self.assertEqual((code, detail["status"]), (200, "succeeded"))

        # Every transfer above happened under a live grant; each one is refused now its job ended.
        for cell, job in claimed.items():
            token = client.runtime_tokens[job["claim_id"]]
            ids = {
                "workflow_run_backend_id": str(run_id),
                "workflow_job_run_backend_id": str(job["job_pk"]),
            }
            self.assertIn(
                self._rpc_status(token, "ListArtifacts", ids),
                (401, 403),
                f"{cell} grant outlived its job",
            )

        # Supporting only: the consumer's own report prints its color. Log text certifies nothing.
        for cell, job in claimed.items():
            if not cell.startswith("consume-artifacts/"):
                continue
            code, logs = self._get(f"{self.actions_url}/runs/{run_id}/logs?job={job['job_pk']}")
            self.assertEqual(code, 200, logs)
            text = "".join(c["content"] for c in logs["chunks"])
            self.assertIn(self.expected["cells"][cell]["workspace"]["color"].decode(), text)

        summary_path = os.environ.get("GP_SHARED_MATRIX_EVIDENCE")
        if summary_path:
            Path(summary_path).write_text(
                json.dumps(
                    evidence_summary(evidence, self.bundle_digests), indent=2, sort_keys=True
                )
                + "\n"
            )


class SharedMatrixEvidenceControls(unittest.TestCase):
    """The checks refuse altered evidence. The record here is built from the expected fixture to
    exercise the checks only; it is not run evidence and certifies nothing."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.expected = load_expected()
        cls.good = cls.synthetic_record(cls.expected)

    @staticmethod
    def synthetic_record(expected):
        def archive(entries):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, data in entries.items():
                    zf.writestr(name, data)
            return buf.getvalue()

        defining_needs = {
            "define-matrix": {"result": "success", "outputs": dict(expected["defining"]["outputs"])}
        }
        jobs, artifacts, workspaces, clock = [], [], {}, 0.0
        for n, key_ in enumerate(expected["jobs"], start=1):
            want = expected["defining"] if key_ == "define-matrix" else expected["cells"][key_]
            needs = {}
            for need in expected["needs"][want["job"]]:
                needs[need] = (
                    copy.deepcopy(defining_needs[need])
                    if need == "define-matrix"
                    else {"result": "success", "outputs": {}}
                )
            jobs.append(
                {
                    "key": key_,
                    "job_id": want["job"],
                    "matrix": dict(want.get("matrix", {})),
                    "plan_matrix": dict(want.get("matrix", {})),
                    "status": "succeeded",
                    "conclusion": "success",
                    "started_at": clock + 1,
                    "finished_at": clock + 2,
                    "claims": [1],
                    "steps": [
                        {
                            "phase": "main",
                            "ordinal": o,
                            "name": nm,
                            "conclusion": "success",
                            "exit_code": 0,
                        }
                        for o, nm, _k in want["steps"]
                    ],
                    "launches": [o for o, _n, _k in want["steps"]],
                    "needs": needs,
                    "outputs": dict(expected["defining"]["outputs"])
                    if key_ == "define-matrix"
                    else {},
                }
            )
            clock += 2
            cell = expected["cells"].get(key_)
            if cell and cell["artifact"]:
                body = archive(cell["artifact"]["entries"])
                workspaces[key_] = {
                    "after-step-1": dict(cell["workspace"]),
                    "before-removal": {**cell["workspace"], f"{COPY_DIR}/upload.zip": body},
                }
                artifacts.append(
                    {
                        "id": n,
                        "name": cell["artifact"]["name"],
                        "sha256": sha256(body),
                        "size": len(body),
                        "purged": False,
                        "state": "finalized",
                        "stored": body,
                        "job_key": key_,
                        "granted_from": clock - 1.5,
                        "created_at": clock - 1.2,
                        "closed_at": clock - 1.1,
                        "reported_id": str(n),
                        "reported_digest": f"sha256:{sha256(body)}",
                    }
                )
        for key_, cell in expected["cells"].items():
            if cell["artifact"] is None:
                body = next(a["stored"] for a in artifacts if a["name"] == cell["matrix"]["color"])
                final = {**cell["workspace"], f"{COPY_DIR}/download.zip": body}
                workspaces[key_] = {"after-step-1": dict(final), "before-removal": final}
        return {
            "jobs": jobs,
            "claim_order": list(expected["jobs"]),
            "seen_at_claim": {
                k: {p: "succeeded" for p in expected["jobs"] if p.startswith("produce-")}
                for k in expected["jobs"]
                if k.startswith("consume-")
            },
            "later_poll": None,
            "runs_in_repository": 1,
            "artifacts": artifacts,
            "workspaces": workspaces,
        }

    def altered(self, change):
        record = copy.deepcopy(self.good)
        change(record)
        return record

    def job(self, record, key_):
        return next(j for j in record["jobs"] if j["key"] == key_)

    def test_the_unaltered_record_passes(self):
        check_evidence(self.good, self.expected)

    def assertRefused(self, change, fragment):
        with self.assertRaises(AssertionError) as caught:
            check_evidence(self.altered(change), self.expected)
        self.assertIn(fragment, str(caught.exception))

    def test_cell_selection(self):
        red, green = "produce-artifacts/color=red", "produce-artifacts/color=green"

        def swap_matrix(r):
            self.job(r, red)["matrix"], self.job(r, green)["matrix"] = (
                {"color": "green"},
                {"color": "red"},
            )

        def extra_job(r):
            r["jobs"].append(
                {**copy.deepcopy(self.job(r, red)), "key": "produce-artifacts/color=red#2"}
            )

        def missing_job(r):
            r["jobs"] = [j for j in r["jobs"] if j["key"] != "consume-artifacts/color=blue"]

        def wrong_outputs(r):
            self.job(r, red)["needs"]["define-matrix"]["outputs"] = {"colors": '["red", "green"]'}

        def retried(r):
            self.job(r, green)["claims"] = [1, 2]

        def relaunched(r):
            self.job(r, green)["launches"] = [1, 2, 2]

        def later_job(r):
            r["later_poll"] = {"claim_id": "extra"}

        for change, fragment in (
            (swap_matrix, "matrix"),
            (extra_job, "8 jobs"),
            (missing_job, "6 jobs"),
            (wrong_outputs, "received outputs"),
            (retried, "claim generations"),
            (relaunched, "launches"),
            (later_job, "later poll"),
        ):
            with self.subTest(change=change.__name__):
                self.assertRefused(change, fragment)

    def test_ordering(self):
        blue_in, red_out = "consume-artifacts/color=blue", "produce-artifacts/color=red"

        def early_start(r):
            self.job(r, blue_in)["started_at"] = self.job(r, red_out)["finished_at"] - 0.5

        def early_claim(r):
            order = r["claim_order"]
            order[3], order[4] = order[4], order[3]

        def claimed_while_running(r):
            r["seen_at_claim"][blue_in][red_out] = "running"

        def missing_states(r):
            del r["seen_at_claim"][blue_in]

        def producer_before_definition(r):
            self.job(r, red_out)["started_at"] = self.job(r, "define-matrix")["finished_at"] - 1

        for change, fragment in (
            (early_start, "before every producer finished"),
            (early_claim, "claims"),
            (claimed_while_running, "claimed while producers"),
            (producer_before_definition, "before define-matrix finished"),
            (missing_states, "missing producer states"),
        ):
            with self.subTest(change=change.__name__):
                self.assertRefused(change, fragment)

    def test_content_and_digests(self):
        red_out, red_in = "produce-artifacts/color=red", "consume-artifacts/color=red"

        def artifact(r, name):
            return next(a for a in r["artifacts"] if a["name"] == name)

        def no_newline(r):
            r["workspaces"][red_in]["before-removal"]["color"] = b"red"

        def sibling_download(r):
            r["workspaces"][red_in]["before-removal"][f"{COPY_DIR}/download.zip"] = artifact(
                r, "green"
            )["stored"]

        def stored_bytes_changed(r):
            artifact(r, "blue")["stored"] = artifact(r, "blue")["stored"] + b"\0"

        def recorded_digest_changed(r):
            artifact(r, "green")["sha256"] = "0" * 64

        def wrong_owner(r):
            artifact(r, "red")["job_key"] = "produce-artifacts/color=green"

        def repeated_digest(r):
            artifact(r, "red")["sha256"] = artifact(r, "green")["sha256"]

        def extra_entry(r):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("color", b"red\n")
                zf.writestr("extra", b"x")
            r["workspaces"][red_out]["before-removal"][f"{COPY_DIR}/upload.zip"] = buf.getvalue()

        def extra_directory(r):
            # Keep all transfer evidence consistent so only the archive member check can fail.
            row = artifact(r, "red")
            buf = io.BytesIO(row["stored"])
            with zipfile.ZipFile(buf, "a") as zf:
                zf.writestr("extra/", b"")
            data = buf.getvalue()
            digest = sha256(data)
            row.update(
                stored=data, size=len(data), sha256=digest, reported_digest=f"sha256:{digest}"
            )
            r["workspaces"][red_out]["before-removal"][f"{COPY_DIR}/upload.zip"] = data
            for snapshot in r["workspaces"][red_in].values():
                snapshot[f"{COPY_DIR}/download.zip"] = data

        def producer_wrote_other_color(r):
            r["workspaces"][red_out]["after-step-1"]["color"] = b"blue\n"

        def upload_after_job(r):
            artifact(r, "red")["closed_at"] = self.job(r, red_out)["finished_at"] + 1

        for change, fragment in (
            (no_newline, f"{red_in} color"),
            (sibling_download, "received another archive"),
            (stored_bytes_changed, "stored blue differs from its row"),
            (recorded_digest_changed, "stored green differs from its row"),
            (wrong_owner, "belongs to"),
            (repeated_digest, "digests repeat"),
            (extra_entry, "sent archive entries"),
            (extra_directory, "sent archive entries"),
            (producer_wrote_other_color, "after step 1"),
            (upload_after_job, "outside its producer's permit"),
        ):
            with self.subTest(change=change.__name__):
                self.assertRefused(change, fragment)
