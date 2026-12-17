"""M7 item 37: what the platform itself retains from an ordinary secret-bearing run.

A live confined executor runs a succeeding and a failing job that both receive synthetic secrets.
Every permit and observation goes through the real supervisor API, and each job uploads a harmless
artifact through the artifact v4 service while it runs. The checks then look for the secret values,
each line of a multi-line value, and their JSON-escaped forms in everything the server shows or
keeps: logs, annotations, outputs, failure reasons, artifact metadata, downloaded and stored archive
entries, audit, receipts, the database, the data directory and a stopped-writer copy of both.

This is evidence about the platform, not about workflow code. A step that writes its own secret into
a file it uploads discloses it; nothing here filters uploads.
"""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from django.db import connection
from django.test import SimpleTestCase, TestCase

from hosting import artifact_store
from hosting.actions import secret_store
from hosting.models import (
    ActionAttempt,
    ActionJob,
    ActionLogChunk,
    ActionStep,
    Audit,
    Receipt,
    RunArtifact,
)

from .test_actions_m6_artifact_rpc import ArtifactRpcHelpers
from .test_actions_m6_artifacts import archive
from .test_actions_m7_secrets import SecretCase

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import executor  # noqa: E402
from workers.actions.confinement import IsolatedJobWorkspace  # noqa: E402

# Disposable synthetic values: never a real credential.
SINGLE = "evidence-Secret-5Kq9vW"
MULTI = "evidence-line-one-3Rt7\nevidence-line-two-8Wy2"
SECRETS = {"SINGLE": SINGLE, "MULTI": MULTI}

WORKFLOW = """name: Evidence
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    env:
      JOB_SECRET: ${{ secrets.SINGLE }}
    outputs:
      leak: ${{ secrets.SINGLE }}
      plain: ${{ steps.use.outputs.plain }}
    steps:
      - id: use
        env:
          MULTI_SECRET: ${{ secrets.MULTI }}
        run: |
          test "$JOB_SECRET" = "${{ secrets.SINGLE }}"
          printf '%8184s%s\\n' '' "$JOB_SECRET"
          echo "val=${{ secrets.SINGLE }}"
          printf 'multi=%s\\n' "$MULTI_SECRET"
          echo "out=$JOB_SECRET" >> "$GITHUB_OUTPUT"
          echo "plain=ok" >> "$GITHUB_OUTPUT"
          echo "::warning file=$JOB_SECRET::warned about $JOB_SECRET"
          mkdir -p out
          printf 'delivered %s bytes in %s lines\\n' "${#JOB_SECRET}" "$(printf '%s\\n' "$MULTI_SECRET" | wc -l)" > out/report.txt
          echo "report written"
  probe:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - id: collect
        env:
          MULTI_SECRET: ${{ secrets.MULTI }}
        run: |
          mkdir -p out
          printf 'probe saw %s bytes\\n' "${#MULTI_SECRET}" > out/diagnostics.txt
          printf 'second=%s\\n' "$MULTI_SECRET"
      - id: fail
        run: |
          echo "::error::failing with ${{ secrets.SINGLE }}"
          echo "failing with ${{ secrets.SINGLE }}" >&2
          exit 1
  consume:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo consume
"""

# The executor gets small limits so the live job stays cheap on a shared host; the server's plan is
# otherwise passed through unchanged, and limits play no part in secret delivery.
EXECUTOR_LIMITS = {
    "vcpus": 1,
    "memory_mib": 256,
    "pids_max": 64,
    "scratch_mib": 16,
    "egress_policy": "deny",
    "setup_timeout_seconds": 60,
    "job_timeout_seconds": 120,
    "cleanup_timeout_seconds": 60,
}

ARTIFACT_NAMES = {"build": "dist", "probe": "diagnostics"}


def secret_forms(values):
    """(label, bytes) for each searched form: the whole value, each line of a multi-line value, and
    the JSON-escaped form a JSON column or response would hold. Labels never contain the value."""
    forms = []
    for name, value in sorted(values.items()):
        forms.append((f"{name}[whole]", value.encode()))
        escaped = json.dumps(value)[1:-1]
        if escaped != value:
            forms.append((f"{name}[json]", escaped.encode()))
        lines = value.split("\n")
        if len(lines) > 1:
            forms.extend((f"{name}[line {n}]", line.encode()) for n, line in enumerate(lines, 1) if line)
    return forms


def hits(data, values):
    """The labels of the secret forms found in `data` (bytes or str)."""
    blob = data.encode() if isinstance(data, str) else bytes(data)
    return [label for label, form in secret_forms(values) if form in blob]


def zip_entries(data):
    """{name: decoded bytes} of a zip archive, or None when `data` is not one."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return None
    with zipfile.ZipFile(io.BytesIO(data)) as archive_:
        return {info.filename: archive_.read(info) for info in archive_.infolist() if not info.is_dir()}


def scan_tree(root, values):
    """Scan every regular file under `root`, the decoded entries of each zip and the SQL dump of
    each SQLite database. Returns (findings, counts); findings name paths and labels only."""
    findings, counts = [], {"files": 0, "zip_entries": 0, "databases": 0}
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        counts["files"] += 1
        rel = str(path.relative_to(root))
        if found := hits(rel, values):
            rel = f"file #{counts['files']}"
            findings.append((rel, found))
        data = path.read_bytes()
        if found := hits(data, values):
            findings.append((rel, found))
        for name, body in (zip_entries(data) or {}).items():
            counts["zip_entries"] += 1
            if found := hits(name, values):
                name = f"entry #{counts['zip_entries']}"
                findings.append((f"{rel}!{name}", found))
            if found := hits(body, values):
                findings.append((f"{rel}!{name}", found))
        if data.startswith(b"SQLite format 3\x00"):
            counts["databases"] += 1
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                dump = "\n".join(db.iterdump())
            if found := hits(dump, values):
                findings.append((f"{rel}:dump", found))
    return findings, counts


class AbsenceAssertions:
    def assertAbsent(self, where, data, values=SECRETS):
        found = hits(data, values)
        # The message names the place and the form, never the value.
        self.assertEqual(found, [], f"{where} holds secret forms {found}")


class _ServerBridge:
    """The supervisor client `execute_claimed_job` expects, answered by the real supervisor API.

    Heartbeats are not forwarded: they arrive from another thread, which the test database cannot
    serve, and a job this short never needs its lease extended."""

    def __init__(self, case):
        self.case = case
        self.grants = None
        self.sent = []

    def request_permit(self, claim_id, **_kw):
        resp = self.case.sup_post(
            self.case.token, f"/api/v1/actions/supervisor/claims/{claim_id}/permit", {"message_id": f"{claim_id}-p"}
        )
        self.case.assertEqual(resp.status_code, 200, resp.content[:200])
        self.grants = resp.json()["grants"]
        return resp.json()

    def observe(self, claim_id, *, sequence, message_id, kind, job_digest, machine_id, scope_id, payload, **_kw):
        body = {
            "sequence": sequence,
            "message_id": message_id,
            "kind": kind,
            "job_digest": job_digest,
            "machine_id": machine_id,
            "scope_id": scope_id,
            "payload": payload,
        }
        with self.case.captureOnCommitCallbacks(execute=True):
            resp = self.case.sup_post(self.case.token, f"/api/v1/actions/supervisor/claims/{claim_id}/observe", body)
        self.case.assertEqual(resp.status_code, 200, f"{kind}: {resp.status_code}")
        self.sent.append((kind, payload))
        return resp.json()

    def heartbeat(self, claim_id, **_kw):
        return {}


class _UploadingWorkspace(IsolatedJobWorkspace):
    """After the first step, copies the job's `out/` directory from its tmpfs, as upload-artifact
    would read it, and hands it to the test to upload while the job still runs."""

    upload = None

    def run_shell_step(self, **kw):
        result = super().run_shell_step(**kw)
        if kw.get("ordinal") == 1 and type(self).upload is not None:
            exported = Path(tempfile.mkdtemp(prefix="gp-m7-out-", dir=self.scratch_root))
            self.export_workspace_dir("out", exported)
            type(self).upload(exported)
        return result


class _Rpc(ArtifactRpcHelpers):
    """The M6 artifact RPC helpers on a test case whose own `ok` checks API responses."""

    def __init__(self, case):
        self.case, self.client = case, case.client

    def __getattr__(self, name):
        return getattr(self.case, name)


class SecretRetentionEvidenceTests(AbsenceAssertions, SecretCase):
    """A live confined job: requires bwrap and a systemd user session, like the M7h2 executor tests."""

    workflow = WORKFLOW

    def setUp(self):
        super().setUp()
        self.ok(self.put("SINGLE", SINGLE, 0))
        self.ok(self.put("MULTI", MULTI, 0))
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        os.chmod(self.scratch, 0o700)
        self.uploaded = {}
        self.rpc = _Rpc(self)

    def run_live(self, claimed, scope):
        """Run a claimed job in the confined executor; return the bridge that carried it."""
        bridge = _ServerBridge(self)
        job_id = claimed["plan"]["job_id"]
        ids = {"workflow_run_backend_id": str(ActionJob.objects.get(pk=claimed["job_pk"]).attempt.run_id),
               "workflow_job_run_backend_id": str(claimed["job_pk"])}

        def upload(exported):
            entries = sorted(p for p in exported.rglob("*") if p.is_file())
            body = archive(*((str(p.relative_to(exported)), p.read_bytes()) for p in entries),
                           compression=zipfile.ZIP_DEFLATED)
            running = SimpleNamespace(runtime_token=bridge.grants["runtime_token"], ids=ids)
            _url, finalized = self.rpc.upload(running, ARTIFACT_NAMES[job_id], body)
            self.uploaded[job_id] = (int(finalized["artifact_id"]), body)

        plan = {**claimed["plan"], "limits": {**claimed["plan"]["limits"], **EXECUTOR_LIMITS}}
        _UploadingWorkspace.upload = staticmethod(upload)
        try:
            executor.execute_claimed_job(
                bridge,
                claim_info={**claimed, "plan": plan},
                machine_id="m-durable",
                scope_id=scope,
                scratch_root=str(self.scratch),
                workspace_factory=_UploadingWorkspace,
            )
        finally:
            _UploadingWorkspace.upload = None
        return bridge

    def run_consumer(self, claimed, scope):
        """Drive `consume` through the supervisor API and download `dist` as a same-run reader."""
        bridge = _ServerBridge(self)
        cid = claimed["claim_id"]
        permit = bridge.request_permit(cid)
        seq = iter(range(1, 100))

        def obs(kind, payload):
            bridge.observe(cid, sequence=next(seq), message_id=f"{cid}-{kind}-{len(bridge.sent)}", kind=kind,
                           job_digest=claimed["job_digest"], machine_id="m-durable", scope_id=scope, payload=payload)

        obs("launch_ack", {"permit_id": permit["permit_id"]})
        ids = {"workflow_run_backend_id": str(ActionJob.objects.get(pk=claimed["job_pk"]).attempt.run_id),
               "workflow_job_run_backend_id": str(claimed["job_pk"])}
        token = bridge.grants["runtime_token"]
        listed = self.rpc.ok(token, "ListArtifacts", {**ids, "name_filter": "dist"})
        entry = listed["artifacts"][0]
        signed = self.rpc.ok(token, "GetSignedArtifactURL", {
            "workflow_run_backend_id": entry["workflow_run_backend_id"],
            "workflow_job_run_backend_id": entry["workflow_job_run_backend_id"],
            "name": "dist",
        })
        download = self.rpc.blob("get", signed["signed_url"])
        self.assertEqual(download.status_code, 200)
        for step in claimed["plan"]["steps"]:
            obs("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            obs("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
        obs("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        obs("complete", {})
        return {"listed": listed, "signed": signed, "download": download.content}

    def run_everything(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt = ActionAttempt.objects.get(run_id=resp.json()["id"])
        bridges, consumer = {}, None
        for _ in range(6):
            with self.captureOnCommitCallbacks(execute=True):
                claimed = self.poll(self.token, scope := next(self.scopes))
            if claimed is None:
                break
            if claimed["plan"]["job_id"] == "consume":
                consumer = self.run_consumer(claimed, scope)
            else:
                bridges[claimed["plan"]["job_id"]] = self.run_live(claimed, scope)
        self.assertEqual(set(bridges), {"build", "probe"})
        self.assertIsNotNone(consumer)
        attempt.refresh_from_db()
        return attempt, bridges, consumer

    def test_a_secret_bearing_run_leaves_no_plaintext_in_what_the_platform_retains(self):
        attempt, bridges, consumer = self.run_everything()
        build, probe, consume = (self.job(attempt, name) for name in ("build", "probe", "consume"))

        # Positive controls: both jobs received the real values, ran, and produced their evidence.
        for job_id, bridge in bridges.items():
            self.assertTrue(bridge.grants["secrets"] == SECRETS, f"{job_id} did not receive the stored values")
        self.assertEqual((attempt.status, build.status, probe.status, consume.status),
                         ("succeeded", "succeeded", "failed", "succeeded"))
        ends = {job: [p for k, p in b.sent if k == "step_end"] for job, b in bridges.items()}
        self.assertEqual([e["exit_code"] for e in ends["build"]], [0])
        self.assertEqual([e["exit_code"] for e in ends["probe"]], [0, 1])

        # Every check below that compares retained text runs after the absence check on that text,
        # and states its expectation without echoing the text, so no failure can print a secret.

        # Logs as the owner reads them: masked lines, both lines of the multi-line value masked.
        logs = {}
        for job in (build, probe):
            resp = self.owner.get(f"{self.actions_url}/runs/{attempt.run_id}/logs", {"job": job.pk})
            self.assertEqual(resp.status_code, 200, resp.status_code)
            self.assertAbsent(f"{job.job_id} log response", resp.content)
            logs[job.job_id] = "".join(c["content"] for c in resp.json()["chunks"])
            self.assertAbsent(f"{job.job_id} joined log", logs[job.job_id])
        # The first value begins eight bytes before the executor's 8192-byte stdout read boundary.
        self.assertTrue(logs["build"].startswith(" " * 8184 + "***\n"), "split value was not masked")
        for job_id, line in (
            ("build", "val=***\n"),
            ("build", "multi=***\n***\n"),
            ("build", "report written\n"),
            ("probe", "second=***\n***\n"),
            ("probe", "failing with ***\n"),
        ):
            self.assertTrue(line in logs[job_id], f"{job_id} log lacks the masked line {line!r}")

        # Outputs and annotations: the secret-bearing ones are dropped or masked, the plain one kept.
        step = ActionStep.objects.get(job=build, phase="main", ordinal=1)
        failing = ActionStep.objects.get(job=probe, phase="main", ordinal=2)
        complete = [p for k, p in bridges["build"].sent if k == "complete"][0]
        self.assertAbsent("build step outputs", json.dumps(step.outputs))
        self.assertAbsent("failing step outputs", json.dumps(failing.outputs))
        self.assertAbsent("build job outputs", json.dumps(complete))
        self.assertEqual(sorted(step.outputs), ["_annotations", "plain"])
        self.assertEqual(step.outputs["plain"], "ok")
        self.assertEqual([(a["file"], a["message"]) for a in step.outputs["_annotations"]], [("***", "warned about ***")])
        self.assertEqual((failing.exit_code, failing.conclusion), (1, "failure"))
        self.assertEqual([a["message"] for a in failing.outputs["_annotations"]], ["failing with ***"])
        self.assertEqual(complete["job_outputs"], {"plain": "ok"})

        # Run detail, the artifact listing and the failure as members see them.
        detail = self.owner.get(f"{self.actions_url}/runs/{attempt.run_id}")
        listing = self.owner.get(f"{self.actions_url}/runs/{attempt.run_id}/artifacts")
        for where, resp in (("run detail", detail), ("artifact listing", listing)):
            self.assertEqual(resp.status_code, 200, resp.status_code)
            self.assertAbsent(where, resp.content)
        self.assertEqual(sorted(i["name"] for i in listing.json()["items"]), ["diagnostics", "dist"])
        self.assertTrue('"failed"' in detail.content.decode(), "run detail does not show the failed job")

        # Artifacts: retained for both jobs, downloaded intact, decoded entries hold only the report.
        self.assertEqual(set(self.uploaded), {"build", "probe"})
        expected = {
            "build": {"report.txt": f"delivered {len(SINGLE)} bytes in 2 lines\n".encode()},
            "probe": {"diagnostics.txt": f"probe saw {len(MULTI)} bytes\n".encode()},
        }
        for job_id, (artifact_id, body) in self.uploaded.items():
            row = RunArtifact.objects.get(pk=artifact_id)
            stored = artifact_store.content(row)
            self.assertAbsent(f"{job_id} stored artifact", stored)
            entries = zip_entries(stored)
            self.assertIsNotNone(entries, f"{job_id} artifact is not a zip archive")
            for name, entry in entries.items():
                self.assertAbsent(f"{job_id} artifact entry name", name)
                self.assertAbsent(f"{job_id} artifact entry {name}", entry)
            self.assertAbsent(f"{job_id} artifact name", row.filename)
            self.assertEqual((row.filename, row.sha256, row.purged), (ARTIFACT_NAMES[job_id], hashlib.sha256(body).hexdigest(), False))
            self.assertTrue(stored == body, f"{job_id} stored artifact differs from the upload")
            self.assertEqual(entries, expected[job_id])
        self.assertAbsent("same-run artifact download", consumer["download"])
        self.assertAbsent("same-run artifact RPC responses", json.dumps(
            {"listed": consumer["listed"], "signed": consumer["signed"]}))
        self.assertTrue(consumer["download"] == self.uploaded["build"][1], "the same-run download differs from the upload")

        # Audit and receipts were written for the secret writes, by name and digest only.
        self.assertEqual(
            sorted(Audit.objects.filter(subject__in=["SINGLE", "MULTI"]).values_list("subject", flat=True)),
            ["MULTI", "SINGLE"],
        )
        receipts = Receipt.objects.filter(endpoint__contains="/actions/secrets/")
        self.assertEqual(receipts.count(), 2)
        self.assertAbsent("audit rows", json.dumps(list(Audit.objects.values()), default=str))
        self.assertAbsent("receipts", json.dumps(list(receipts.values()), default=str))
        self.assertTrue(ActionLogChunk.objects.filter(job=build, content__contains="val=***").exists())

        # Everything the supervisor sent, and everything the database and data directory hold.
        self.assertAbsent("supervisor observations", json.dumps([b.sent for b in bridges.values()]))
        self.assertAbsent("database dump", self.dump())
        findings, counts = scan_tree(self.root, SECRETS)
        self.assertEqual(findings, [], f"data directory holds secret forms at {findings}")
        self.assertGreaterEqual(counts["zip_entries"], 2)

        self.check_stopped_writer_copy()

    def check_stopped_writer_copy(self):
        """Fixture-level offline copy: the stopped test database and the data directory, copied
        whole into a fresh private directory, open and read back, and hold no secret form.

        This is not a full installation restore: the database is a snapshot of the test's own
        connection, and no restored server or worker is started."""
        copy_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "copy"
        shutil.copytree(self.root, copy_root, symlinks=True)
        database = copy_root / "platform-copy.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("\n".join(connection.connection.iterdump()))
        os.chmod(database, 0o600)
        self.assertFalse(any(p.name == self.key_file.name for p in copy_root.rglob("*")),
                         "the secret key file lives outside the data directory")

        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
            artifacts = db.execute(
                "SELECT a.filename, a.sha256, a.size, r.repo_id, r.token FROM hosting_runartifact a"
                " JOIN hosting_artifactreservation r ON r.id = a.reservation_id ORDER BY a.filename"
            ).fetchall()
            masked = db.execute("SELECT count(*) FROM hosting_actionlogchunk WHERE content LIKE '%val=***%'").fetchone()[0]
            secret_rows = db.execute(
                "SELECT repo_id, name, version, key_id, nonce, ciphertext FROM hosting_actionsecret ORDER BY name"
            ).fetchall()
        self.assertEqual([a[0] for a in artifacts], ["diagnostics", "dist"])
        self.assertEqual(masked, 1)
        for filename, sha256, size, repo_id, token in artifacts:
            copied = (copy_root / "artifacts" / str(repo_id) / "actions" / token).read_bytes()
            self.assertEqual((len(copied), hashlib.sha256(copied).hexdigest()), (size, sha256))
            self.assertIsNotNone(zip_entries(copied), filename)
        # The copied ciphertext is the stored value, recoverable only with the separate key file.
        keys = secret_store.load_keys()
        recovered = {
            name: secret_store.decrypt(keys, SimpleNamespace(
                repo_id=repo_id, name=name, version=version, key_id=key_id, nonce=nonce, ciphertext=ciphertext))
            for repo_id, name, version, key_id, nonce, ciphertext in secret_rows
        }
        self.assertTrue(recovered == SECRETS, "the copied secret rows did not decrypt to the stored values")

        findings, counts = scan_tree(copy_root, SECRETS)
        self.assertEqual(findings, [], f"offline copy holds secret forms at {findings}")
        self.assertEqual(counts["databases"], 1)
        self.assertGreaterEqual(counts["zip_entries"], 2)


class AbsenceCheckControls(AbsenceAssertions, SimpleTestCase):
    """Negative controls: the absence checks above catch a planted sentinel in every form and
    container they search, and their failures never print it."""

    SENTINEL = {"PLANTED": "planted-Sentinel-0Zx4\nplanted-tail-6Lm1"}

    def test_each_form_is_found(self):
        whole, tail = "planted-Sentinel-0Zx4\nplanted-tail-6Lm1", "planted-tail-6Lm1"
        self.assertEqual(hits(f"x{whole}y", self.SENTINEL), ["PLANTED[whole]", "PLANTED[line 1]", "PLANTED[line 2]"])
        self.assertEqual(hits(f"log: {tail}\n", self.SENTINEL), ["PLANTED[line 2]"])
        self.assertIn("PLANTED[json]", hits(json.dumps({"v": whole}), self.SENTINEL))
        self.assertEqual(hits("planted-Sentinel-0Z", self.SENTINEL), [])

    def test_a_failure_names_the_form_but_not_the_value(self):
        with self.assertRaises(AssertionError) as caught:
            self.assertAbsent("control", "x planted-tail-6Lm1 y", self.SENTINEL)
        message = str(caught.exception)
        self.assertIn("PLANTED[line 2]", message)
        self.assertFalse("planted-tail-6Lm1" in message or "planted-Sentinel-0Zx4" in message,
                         "the failure message echoes the planted value")

    def test_a_path_or_archive_name_cannot_put_a_value_in_the_report(self):
        with tempfile.TemporaryDirectory() as root:
            name = "planted-tail-6Lm1"
            Path(root, name).write_bytes(archive((name, b"report")))
            findings, _ = scan_tree(root, self.SENTINEL)
        self.assertTrue(len(findings) >= 2)
        self.assertIn("PLANTED[line 2]", str(findings))
        self.assertFalse(name in str(findings), "the report echoed a planted filename")

    def test_deflated_archive_entries_and_databases_are_decoded(self):
        with tempfile.TemporaryDirectory() as root:
            body = archive(("deep/entry.txt", b"pad " * 64 + b"planted-Sentinel-0Zx4" + b" pad" * 64),
                           compression=zipfile.ZIP_DEFLATED)
            self.assertEqual(hits(body, self.SENTINEL), [], "compressed bytes alone would hide the value")
            Path(root, "artifact").write_bytes(body)
            Path(root, "clean.txt").write_text("nothing here\n")
            with closing(sqlite3.connect(Path(root, "db.sqlite3"))) as db, db:
                db.execute("CREATE TABLE t (v TEXT)")
                db.execute("INSERT INTO t VALUES (?)", ("prefix planted-tail-6Lm1",))
            findings, counts = scan_tree(root, self.SENTINEL)
        self.assertEqual(findings, [
            ("artifact!deep/entry.txt", ["PLANTED[line 1]"]),
            ("db.sqlite3", ["PLANTED[line 2]"]),
            ("db.sqlite3:dump", ["PLANTED[line 2]"]),
        ])
        self.assertEqual((counts["files"], counts["zip_entries"], counts["databases"]), (3, 1, 1))


class DatabaseDumpControl(AbsenceAssertions, TestCase):
    """The database dump the live test scans is the test database itself: a planted row shows up."""

    def test_a_planted_row_is_found_in_the_dump(self):
        dump = lambda: "\n".join(connection.connection.iterdump())  # noqa: E731
        self.assertEqual(hits(dump(), AbsenceCheckControls.SENTINEL), [])
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE evidence_control (v TEXT)")
            cursor.execute("INSERT INTO evidence_control VALUES (%s)", ["x planted-Sentinel-0Zx4\nplanted-tail-6Lm1 y"])
        with self.assertRaises(AssertionError):
            self.assertAbsent("control dump", dump(), AbsenceCheckControls.SENTINEL)
