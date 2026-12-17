"""M5b checklist item 30: concurrency groups contended by independent processes.

The serial behaviour (replacement, FIFO, queue bounds, incompatible options, cancel-in-progress,
wait timeout, orphan release) is covered in test_actions_m5_concurrency.py. These tests add the
missing evidence that two processes with separate Django connections to one file-backed SQLite
database, in the production IMMEDIATE transaction mode, cannot both take a group.

Each lane starts two fresh contender processes (actions_race_child.py). Both run the real public
API up to the contested write and then announce themselves on a pipe; the parent checks from a
read-only sqlite3 connection that neither has written its slot yet and only then releases them,
together or in a forced order. The sequenced lanes pin down each legitimate outcome; the
simultaneous lane lets SQLite pick the winner and accepts only those outcomes. Every assertion on
the final state reads the database file directly, not through either contender.

What this cannot establish: that the simultaneous lane overlapped its write transactions at the
SQLite lock on every run (the evidence file records the timings), or anything about other
databases or a multi-host deployment.
"""

import hashlib
import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
BARRIER_SECONDS = 60
CHILD_SECONDS = 90

INPUTS = """  workflow_dispatch:
    inputs:
      lane:
        type: string
        required: true
"""
STEPS = """    runs-on: ubuntu-latest
    steps:
      - run: echo work
"""
WORKFLOWS = {
    # The same group spelled in different case, once per level.
    "race-workflow.yml": f"name: Race Workflow\non:\n{INPUTS}concurrency: RACE-${{{{ inputs.lane }}}}\n"
    f"jobs:\n  work:\n{STEPS}",
    "race-job.yml": f"name: Race Job\non:\n{INPUTS}jobs:\n  work:\n"
    f"    concurrency: race-${{{{ inputs.lane }}}}\n{STEPS}",
    "holder.yml": f"name: Holder\non:\n{INPUTS}concurrency: Swap-${{{{ inputs.lane }}}}\njobs:\n  work:\n{STEPS}",
    "canceller.yml": f"name: Canceller\non:\n{INPUTS}concurrency:\n  group: swap-${{{{ inputs.lane }}}}\n"
    f"  cancel-in-progress: true\njobs:\n  work:\n{STEPS}",
}


def group_key(group):
    return hashlib.sha256(group.casefold().encode("utf-8")).hexdigest()


def moment(text):
    return datetime.fromisoformat(text)


class ChildFailed(AssertionError):
    pass


class Child:
    """One fresh Python process in its own session, with a ready pipe and a release pipe."""

    def __init__(self, role, payload, env, scratch):
        self.role = role
        self.out = tempfile.TemporaryFile(dir=scratch)
        self.err = tempfile.TemporaryFile(dir=scratch)
        self.ready, ready_w = os.pipe()
        go_r, self.go = os.pipe()
        self.proc = None
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "hosting.tests.actions_race_child", role],
                cwd=BACKEND,
                env={**env, "RACE_READY_FD": str(ready_w), "RACE_GO_FD": str(go_r)},
                stdin=subprocess.PIPE,
                stdout=self.out,
                stderr=self.err,
                pass_fds=(ready_w, go_r),
                start_new_session=True,
            )
            self.proc.stdin.write(json.dumps(payload).encode())
            self.proc.stdin.close()
        except BaseException:
            self.close()
            raise
        finally:
            os.close(ready_w)
            os.close(go_r)

    def stderr_tail(self):
        self.err.seek(0)
        return self.err.read().decode(errors="replace")[-4000:]

    def failure(self, what):
        return ChildFailed(f"{self.role} child {what}:\n{self.stderr_tail()}")

    def wait_ready(self, deadline):
        line = b""
        while not line.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.ready], [], [], remaining)[0]:
                raise self.failure("did not reach the contested operation in time")
            chunk = os.read(self.ready, 64)
            if not chunk:
                raise self.failure("exited before the contested operation")
            line += chunk
        return line.decode().strip()

    def release(self):
        os.write(self.go, b"g")

    def exited(self):
        """Whether the leader has exited, without reaping it."""
        if self.proc.returncode is not None:
            return True
        flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
        return os.waitid(os.P_PID, self.proc.pid, flags) is not None

    def finish(self, deadline):
        # A short poll rather than a blocking wait: reaping would free the group ID before the
        # rest of the group is killed.
        while not self.exited():
            if time.monotonic() >= deadline:
                raise self.failure("did not finish in time")
            time.sleep(0.01)
        self.reap()
        if self.proc.returncode != 0:
            raise self.failure(f"exited with {self.proc.returncode}")
        self.out.seek(0)
        lines = self.out.read().decode().strip().splitlines()
        if not lines:
            raise self.failure("printed no report")
        return json.loads(lines[-1])

    def reap(self):
        """Kill whatever remains of the process group, then reap the leader.

        The leader stays a zombie until `wait`, so its group ID cannot be reused while it is
        signalled; this also stops an evaluator the child may have left running."""
        if self.proc is None or self.proc.returncode is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(timeout=10)

    def close(self):
        try:
            self.reap()
        finally:
            for fd in (self.ready, self.go):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self.out.close()
            self.err.close()


class Children:
    """Owns every child it starts and always kills and reaps them, even when a peer fails."""

    def __init__(self, env, scratch):
        self.env, self.scratch, self.children = env, scratch, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        errors = []
        for child in self.children:
            try:
                child.close()
            except Exception as error:  # Keep closing the others; report after.
                errors.append(error)
        if errors and exc[0] is None:
            raise errors[0]

    def start(self, role, payload):
        child = Child(role, payload, self.env, self.scratch)
        self.children.append(child)
        return child

    def run(self, role, payload):
        return self.start(role, payload).finish(time.monotonic() + CHILD_SECONDS)


class ConcurrencyRaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmp = tempfile.TemporaryDirectory(prefix="gp-m5-race-")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.scratch = root / "scratch"
        cls.scratch.mkdir(mode=0o700)
        data = root / "data"
        data.mkdir(mode=0o700)
        cls.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_PLATFORM_")},
            "DJANGO_SETTINGS_MODULE": "hosting.settings",
            "GIT_PLATFORM_DATA": str(data),
            "GIT_PLATFORM_ACTIONS_ENABLED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if "GIT_PLATFORM_ACTIONS_NODE_BIN" in os.environ:
            cls.env["GIT_PLATFORM_ACTIONS_NODE_BIN"] = os.environ["GIT_PLATFORM_ACTIONS_NODE_BIN"]
        subprocess.run(
            [sys.executable, "-B", "manage.py", "migrate", "--noinput", "--verbosity=0"],
            cwd=BACKEND,
            env=cls.env,
            check=True,
            capture_output=True,
            timeout=180,
        )
        with Children(cls.env, cls.scratch) as children:
            cls.fixture = children.run("setup", {"workflows": WORKFLOWS})
        cls.db = cls.fixture["db"]

    # ------------------------------------------------------------------ observer

    def query(self, sql, params=()):
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql, params)]

    def slots(self, group):
        """A lane's slots, found by spelling (lanes are ASCII) so the production key is checked."""
        rows = self.query(
            'SELECT id, attempt_id, job_id, "group", group_key, status, reason, acquired_at, finished_at '
            'FROM hosting_actionconcurrency WHERE lower("group") = ? ORDER BY id',
            (group.lower(),),
        )
        self.assertEqual({r.pop("group_key") for r in rows}, {group_key(group)} if rows else set())
        return rows

    def attempt(self, attempt_id):
        return self.query(
            "SELECT status, reason FROM hosting_actionattempt WHERE id = ?", (attempt_id,)
        )[0]

    def jobs(self, attempt_id):
        return self.query(
            "SELECT id, status, reason FROM hosting_actionjob WHERE attempt_id = ? ORDER BY id",
            (attempt_id,),
        )

    def claims(self, attempt_id):
        return [
            r["n"]
            for r in self.query(
                "SELECT COUNT(c.id) AS n FROM hosting_actionjob j LEFT JOIN hosting_jobattempt c "
                "ON c.job_id = j.id WHERE j.attempt_id = ? GROUP BY j.id ORDER BY j.id",
                (attempt_id,),
            )
        ]

    def assertNoDoubleHolders(self):
        self.assertEqual(
            self.query(
                "SELECT group_key FROM hosting_actionconcurrency WHERE status = 'holding' "
                "GROUP BY repo_id, group_key HAVING COUNT(*) > 1"
            ),
            [],
        )

    def assertFinishedCleanly(self, group, attempts):
        """Every slot of the lane is released or cancelled and every job was claimed exactly once."""
        self.assertEqual(
            [s["status"] for s in self.slots(group) if s["status"] in ("holding", "pending")], []
        )
        for attempt_id in attempts:
            self.assertEqual(self.attempt(attempt_id)["status"], "succeeded")
            self.assertEqual([j["status"] for j in self.jobs(attempt_id)], ["succeeded"])
            self.assertEqual(self.claims(attempt_id), [1])
        self.assertNoDoubleHolders()

    # ------------------------------------------------------------------ lanes

    def payload(self, workflow, lane):
        return {
            "repo_id": self.fixture["repo_id"],
            "policy_id": self.fixture["policies"][workflow],
            "commit": self.fixture["commit"],
            "lane": lane,
            "barrier_seconds": BARRIER_SECONDS,
        }

    def contend(self, first, second, order):
        """Wait until both children are at the contested operation, then release them."""
        deadline = time.monotonic() + BARRIER_SECONDS
        first.wait_ready(deadline)
        second.wait_ready(deadline)
        yield  # The caller checks that neither has written yet.
        deadline = time.monotonic() + CHILD_SECONDS
        if order == "together":
            first.release()
            second.release()
            reports = first.finish(deadline), second.finish(deadline)
        else:
            lead, follow = (first, second) if order == "first" else (second, first)
            lead.release()
            lead_report = lead.finish(deadline)
            follow.release()
            follow_report = follow.finish(deadline)
            reports = (
                (lead_report, follow_report) if lead is first else (follow_report, lead_report)
            )
        yield reports

    def evidence(self, record):
        path = os.environ.get("GIT_PLATFORM_RACE_EVIDENCE")
        if path:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"test": self.id(), **record}) + "\n")

    def workflow_and_job_lane(self, lane, order):
        group = f"race-{lane}"
        with Children(self.env, self.scratch) as children:
            wf = children.start("dispatch", self.payload("race-workflow.yml", lane))
            job = children.start("dispatch", self.payload("race-job.yml", lane))
            steps = self.contend(wf, job, order)
            next(steps)
            # Both stand just before `advance` reserves; neither has a slot yet.
            self.assertEqual(self.slots(group), [])
            wf_report, job_report = next(steps)

            wf_id, job_id = wf_report["attempt_id"], job_report["attempt_id"]
            self.assertNotEqual(wf_id, job_id)
            slots = self.slots(group)
            self.assertEqual(sorted(s["attempt_id"] for s in slots), sorted([wf_id, job_id]))
            # The case differs, the group does not.
            self.assertEqual(sorted(s["group"] for s in slots), [f"RACE-{lane}", f"race-{lane}"])
            by_owner = {s["attempt_id"]: s for s in slots}
            self.assertIsNone(by_owner[wf_id]["job_id"])
            self.assertIsNotNone(by_owner[job_id]["job_id"])
            self.assertEqual(sorted(s["status"] for s in slots), ["holding", "pending"])
            holder = next(s["attempt_id"] for s in slots if s["status"] == "holding")
            waiter = wf_id if holder == job_id else job_id
            if order != "together":
                self.assertEqual(holder, wf_id if order == "first" else job_id)
            # Each contender saw the same outcome from inside its own transaction.
            self.assertEqual(
                [r["status"] for r in wf_report["reserves"]], [by_owner[wf_id]["status"]]
            )
            self.assertEqual(
                [r["status"] for r in job_report["reserves"]], [by_owner[job_id]["status"]]
            )
            self.assertEqual(
                self.attempt(waiter), {"status": "waiting", "reason": "concurrency_pending"}
            )
            if waiter == wf_id:
                # A run waiting for its workflow group has no jobs at all.
                self.assertEqual(self.jobs(wf_id), [])
            else:
                self.assertEqual([j["status"] for j in self.jobs(job_id)], ["waiting"])
            self.assertNoDoubleHolders()

            drive = children.run("drive", {"lane": lane, "max_claims": 4})
        # The holder is the only claimable job until it completes; then exactly one promotion.
        self.assertEqual(drive, {"claimed": [holder, waiter], "concurrent": [None, None]})
        final = {s["attempt_id"]: s for s in self.slots(group)}
        self.assertEqual({s["status"] for s in final.values()}, {"released"})
        self.assertGreaterEqual(
            moment(final[waiter]["acquired_at"]), moment(final[holder]["finished_at"])
        )
        self.assertFinishedCleanly(group, [wf_id, job_id])
        self.evidence(
            {
                "lane": lane,
                "order": order,
                "winner": "workflow" if holder == wf_id else "job",
                "workflow": wf_report,
                "job": job_report,
            }
        )

    def cancel_and_release_lane(self, lane, order):
        group = f"swap-{lane}"
        with Children(self.env, self.scratch) as children:
            canceller = children.start("dispatch", self.payload("canceller.yml", lane))
            hold = children.start("hold", self.payload("holder.yml", lane))
            steps = self.contend(canceller, hold, order)
            next(steps)
            # The holder has proven cleanup and still holds; the canceller has not reserved.
            before = self.slots(group)
            self.assertEqual(
                [(s["group"], s["status"]) for s in before], [(f"Swap-{lane}", "holding")]
            )
            holder_id = before[0]["attempt_id"]
            self.assertEqual([j["status"] for j in self.jobs(holder_id)], ["cleaning"])
            cancel_report, hold_report = next(steps)

            self.assertEqual(hold_report["attempt_id"], holder_id)
            successor = cancel_report["attempt_id"]
            slots = {s["attempt_id"]: s for s in self.slots(group)}
            self.assertEqual(set(slots), {holder_id, successor})
            held = self.attempt(holder_id)
            reserved = [r["status"] for r in cancel_report["reserves"]]
            # Only two orderings are legitimate. Cancel first: the holder ends cancelled for the
            # group and its completion promotes the waiting canceller. Completion first: the holder
            # succeeded and released, and the canceller takes the free group at once.
            if held == {"status": "cancelled", "reason": "concurrency_cancelled"}:
                observed = "cancel_first"
                self.assertEqual(reserved, ["pending"])
                self.assertEqual(
                    [(j["status"], j["reason"]) for j in self.jobs(holder_id)],
                    [("cancelled", "concurrency_cancelled")],
                )
            elif held["status"] == "succeeded":
                observed = "complete_first"
                self.assertEqual(reserved, ["holding"])
                self.assertEqual([j["status"] for j in self.jobs(holder_id)], ["succeeded"])
            else:
                self.fail(f"illegitimate holder outcome {held}")
            if order != "together":
                self.assertEqual(observed, "cancel_first" if order == "first" else "complete_first")
            self.assertEqual(
                (slots[holder_id]["status"], slots[holder_id]["reason"]), ("released", "released")
            )
            self.assertEqual(slots[successor]["status"], "holding")
            self.assertGreaterEqual(
                moment(slots[successor]["acquired_at"]), moment(slots[holder_id]["finished_at"])
            )
            self.assertEqual(self.claims(holder_id), [1])
            self.assertEqual([j["status"] for j in self.jobs(successor)], ["waiting"])
            self.assertNoDoubleHolders()

            drive = children.run("drive", {"lane": lane, "max_claims": 4})
        self.assertEqual(drive, {"claimed": [successor], "concurrent": [None]})
        self.assertEqual({s["status"] for s in self.slots(group)}, {"released"})
        self.assertFinishedCleanly(group, [successor])
        self.evidence(
            {
                "lane": lane,
                "order": order,
                "observed": observed,
                "canceller": cancel_report,
                "holder": hold_report,
            }
        )

    # ------------------------------------------------------------------ tests

    def test_workflow_and_job_groups_race_across_processes(self):
        for lane, order in (
            ("wj-wf-first", "first"),
            ("wj-job-first", "second"),
            ("wj-together", "together"),
        ):
            with self.subTest(order=order):
                self.workflow_and_job_lane(lane, order)

    def test_cancel_in_progress_races_release_after_cleanup(self):
        for lane, order in (
            ("cr-cancel-first", "first"),
            ("cr-complete-first", "second"),
            ("cr-together", "together"),
        ):
            with self.subTest(order=order):
                self.cancel_and_release_lane(lane, order)
