"""Single-repository operator queue. Never hold the publication lock across a command."""

import ctypes
import fcntl
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from . import admission, artifact_store, events, launcher, merges, sandbox, workflows
from .errors import Problem, Unavailable
from .export import export
from .models import EXECUTING, Repository, Run, RunLog
from .publication import Busy, locked

RUN_SECONDS = 180
CLEANUP_SECONDS = 5
# Leave the SQLite busy timeout plus a margin for the final commit.
SQL_WAIT_MS = 300
COMMIT_RESERVE = SQL_WAIT_MS / 1000 + 0.05
LAUNCH = ("unit", "cgroup", "launch", "step_index", "invocation")
execution_lock = ContextVar("execution_lock", default=None)


@dataclass
class Capture:
    chunks: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False
    artifacts: dict[str, bytes] = field(default_factory=dict)


@contextmanager
def exclusive(repo):
    path = settings.DATA / f".execution-{repo.pk}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb"):
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise Unavailable("Execution lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy() from None
        token = execution_lock.set((repo.pk, fd))
        try:
            yield
        finally:
            execution_lock.reset(token)


def workspace(run):
    if not run.claim or not re.fullmatch("[0-9a-f]{32}", run.claim):
        raise sandbox.Uncertain()
    return settings.DATA / f".run-{run.repo_id}-{run.claim}"


def prepare(run, path):
    stage = launcher.staging(path)
    stage.mkdir(mode=0o700)
    update(run, workspace=launcher.identity(stage))
    if launcher.identity(stage) != run.workspace or any(stage.iterdir()):
        raise sandbox.Uncertain()
    # Linux rename(2) would silently replace an unrelated empty directory.
    # The no-replace operation keeps the absence check atomic with publication.
    rename = getattr(ctypes.CDLL(None), "renameat2", None)
    at_fdcwd, no_replace = -100, 1
    if not rename or rename(at_fdcwd, os.fsencode(stage), at_fdcwd, os.fsencode(path), no_replace):
        raise sandbox.Uncertain()
    if launcher.identity(path) != run.workspace:
        raise sandbox.Uncertain()


def remove(run, deadline):
    lock = execution_lock.get()
    if not lock or lock[0] != run.repo_id:
        raise sandbox.Uncertain()
    deadline = min(deadline, time.monotonic() + CLEANUP_SECONDS)
    # Leave time to reap a stalled helper. A surviving helper must continue to
    # exclude reconciliation even after the worker has closed its descriptor.
    until = deadline - 0.25
    if time.monotonic() >= until:
        raise sandbox.Uncertain()
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            launcher.__file__,
            "--remove",
            str(workspace(run)),
            run.workspace or "",
            str(until),
        ],
        pass_fds=(lock[1],),
        cwd="/",
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if process.wait(timeout=until - time.monotonic()) != 0:
            raise sandbox.Uncertain()
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=deadline - time.monotonic())
        except subprocess.TimeoutExpired:
            pass
        raise sandbox.Uncertain() from None
    if time.monotonic() >= deadline:
        raise sandbox.Uncertain()


def owned(run):
    return Run.objects.filter(
        pk=run.pk,
        repo_id=run.repo_id,
        claim=run.claim,
        workspace=run.workspace,
        unit=run.unit,
        launch=run.launch,
        invocation=run.invocation,
        step_index=run.step_index,
        cgroup=run.cgroup,
        status__in=EXECUTING,
    )


def update(run, **changes):
    if owned(run).filter(status="running").update(**changes) != 1:
        if owned(run).filter(status="cancelling").exists():
            raise sandbox.Stopped("cancelled")
        raise sandbox.Uncertain()
    for name, value in changes.items():
        setattr(run, name, value)


def blocked(run, current):
    if not admission.authorize(run, current):
        return "blocked", "permission_changed"
    try:
        workflows.current(current, run.workflow_id, run.trigger)
    except Problem:
        return "blocked", "workflow_changed"
    return None


def source(work, run):
    try:
        admission.check_source(work, run.workflow, run.pull, run.oid, run.base_oid, run.generation)
    except Problem as error:
        if error.status >= 500:
            raise
        return "stale", "source_changed"
    return None


def finish(run, status, reason, capture=None):
    if run.launch == "pending" and status == "cancelled":
        run.steps[run.step_index]["status"] = "skipped"
    admission.end_steps(run.steps, status == "cancelled")
    run.status, run.reason, run.finished_at = status, reason, timezone.now()
    run.save(update_fields=["steps", "status", "reason", "finished_at"])
    events.completed(run)
    if capture and capture.chunks:
        RunLog.objects.create(run=run, chunks=capture.chunks, truncated=capture.truncated)


def repository(repo):
    return Repository.objects.select_related("owner").get(pk=repo.pk, ready=True)


def claim(repo):
    with locked(repo) as work:
        merges.ensure_resolved(work)
        with transaction.atomic():
            if Run.objects.filter(repo=repo, status__in=EXECUTING).exists():
                raise sandbox.Uncertain()
            run = (
                Run.objects.filter(repo=repo, status="waiting")
                .select_related("actor", "workflow", "pull", "repo")
                .first()
            )
            if not run:
                return None
            snapshot = repository(repo)
            denied = blocked(run, snapshot)
        stale = None if denied else source(work, run)
        with transaction.atomic():
            current = repository(repo)
            denied = blocked(run, current) or denied
            admission.visibility(current, snapshot)
            if denied or stale:
                finish(run, *(denied or stale))
            else:
                run.claim = secrets.token_hex(16)
                run.status = "running"
                run.started_at = timezone.now()
                run.save(update_fields=["status", "started_at", "claim"])
            return run


def publish(run, reason, capture, deadline):
    deadline -= COMMIT_RESERVE
    if time.monotonic() >= deadline:
        raise sandbox.Uncertain()
    with locked(run.repo, deadline=deadline) as work:
        work.deadline = min(work.deadline, deadline)
        merges.ensure_resolved(work)
        with transaction.atomic():
            snapshot = repository(run.repo)
            denied = blocked(run, snapshot)
        stale = None if denied else source(work, run)
        with transaction.atomic():
            if not owned(run).filter(status__in=("running", "cancelling")).exists():
                raise sandbox.Uncertain()
            current = repository(run.repo)
            denied = blocked(run, current) or denied
            admission.visibility(current, snapshot)
            if time.monotonic() >= deadline:
                raise sandbox.Uncertain()
            if owned(run).filter(cancel_requested=True).exists():
                finish(run, "cancelled", "cancelled", None if denied or stale else capture)
            elif denied or stale:
                finish(run, *(denied or stale))
            else:
                if not reason:
                    reason = artifact_store.publish(run, capture.artifacts)
                finish(run, "failed" if reason else "success", reason, capture)
            if time.monotonic() >= deadline:
                raise sandbox.Uncertain()


def execute(run, deadline, capture):
    path = workspace(run)
    try:
        prepare(run, path)
        export(run, path, deadline - 10)
    except (Problem, OSError, ValueError):
        return "export"

    next_check = 0

    def check():
        nonlocal next_check
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + 0.25
            state = owned(run).values_list("status", flat=True).first()
            if state == "cancelling":
                raise sandbox.Stopped("cancelled")
            if state != "running":
                raise sandbox.Uncertain()

    def authorize(invocation):
        # A single conditional UPDATE commits before the caller can write the permit.
        update(run, invocation=invocation, launch="authorized")

    capacity = sandbox.LOG_LIMIT
    for index, command in enumerate(run.workflow.expanded):
        check()
        if time.monotonic() >= deadline - 12:
            return "timeout"
        try:
            unit, cgroup = sandbox.location(run, index, deadline)
        except sandbox.ISOLATION_ERRORS:
            return "isolation"
        steps = run.steps.copy()
        step = steps[index] = steps[index] | {"status": "running"}
        update(
            run,
            steps=steps,
            unit=unit,
            cgroup=cgroup,
            step_index=index,
            launch="pending",
            invocation=None,
        )
        started = time.monotonic()
        output = bytearray()
        try:
            code, body = sandbox.execute(
                run, path, command, deadline - 7, authorize, check, output, capacity
            )
            step["exit_code"] = code if code >= 0 else None
            reason = "exit" if code else None
            if body is not None:
                if sum(map(len, capture.artifacts.values())) + len(body) > artifact_store.RUN_LIMIT:
                    reason = "artifact_quota"
                else:
                    capture.artifacts[command["name"]] = body
        except sandbox.Stopped as error:
            reason = error.reason
            capture.truncated = reason == "output_limit"
        finally:
            sandbox.cleanup(run, deadline - CLEANUP_SECONDS)
        if reason == "cancelled" and run.launch == "pending":
            return reason
        step["duration_ms"] = int((time.monotonic() - started) * 1000)
        step["status"] = "cancelled" if reason == "cancelled" else "failed" if reason else "success"
        capture.chunks.append(dict(step=step["name"], text=output.decode(errors="replace")))
        capacity -= len(output)
        if reason == "cancelled":
            return reason
        update(run, steps=run.steps, **dict.fromkeys(LAUNCH))
        if reason:
            return reason
    return None


def uncertain(run):
    owned(run).update(status="recovery_required", reason="recovery_required")
    raise sandbox.Uncertain()


def process(repo):
    deadline = time.monotonic() + RUN_SECONDS
    run = claim(repo)
    if not run or run.status != "running":
        return run
    capture = Capture()
    try:
        try:
            reason = execute(run, deadline, capture)
        except sandbox.Stopped as error:
            reason = error.reason
        remove(run, deadline)
        publish(run, reason, capture, deadline)
    except (Problem, OSError, DatabaseError, sandbox.Uncertain):
        uncertain(run)
    return run


def reconcile(repo, cancel_waiting):
    run = Run.objects.filter(repo=repo, status__in=EXECUTING).first()
    if run:
        try:
            deadline = time.monotonic() + 8
            sandbox.cleanup(run, deadline)
            remove(run, deadline)
            artifact_store.interrupted(run)
        except (OSError, sandbox.Uncertain):
            uncertain(run)
    with locked(repo) as work:
        merges.ensure_resolved(work)
        with transaction.atomic():
            if run:
                current = owned(run).first()
                if not current:
                    raise sandbox.Uncertain()
                if current.cancel_requested:
                    finish(current, "cancelled", "cancelled")
                else:
                    finish(current, "failed", "interrupted")
            if cancel_waiting:
                for row in Run.objects.filter(repo=repo, status="waiting"):
                    admission.cancel(row)
    return int(run is not None)


def purge(repo):
    backlog = artifact_store.purge(repo)
    ids = RunLog.objects.filter(
        run__repo=repo, run__finished_at__lte=timezone.now() - admission.RETENTION
    ).values("run_id")[:64]
    RunLog.objects.filter(run_id__in=ids).delete()
    return backlog
