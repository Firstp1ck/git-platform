"""Single-repository operator queue. Never hold the publication lock across a command."""

import fcntl
import os
import re
import secrets
import shutil
import stat
import time
from contextlib import contextmanager

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from . import admission, merges, sandbox, workflows
from .errors import Problem, Unavailable
from .export import export
from .models import EXECUTING, Repository, Run, RunLog
from .publication import Busy, locked

RUN_SECONDS = 180
LAUNCH = ("unit", "cgroup", "launch", "step_index", "invocation")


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
        yield


def workspace(run):
    if not run.claim or not re.fullmatch("[0-9a-f]{32}", run.claim):
        raise sandbox.Uncertain()
    return settings.DATA / f".run-{run.repo_id}-{run.claim}"


def identity(path):
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o777 != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise sandbox.Uncertain()
    return f"{info.st_dev}:{info.st_ino}"


def remove(run):
    path = workspace(run)
    try:
        actual = identity(path)
    except FileNotFoundError:
        return
    if actual != run.workspace:
        raise sandbox.Uncertain()
    shutil.rmtree(path)


def owned(run):
    return Run.objects.filter(
        pk=run.pk,
        repo_id=run.repo_id,
        claim=run.claim,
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
    for field, value in changes.items():
        setattr(run, field, value)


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


def finish(run, status, reason, chunks=()):
    admission.end_steps(run.steps, status == "cancelled")
    run.status, run.reason, run.finished_at = status, reason, timezone.now()
    run.save(update_fields=["steps", "status", "reason", "finished_at"])
    if chunks:
        RunLog.objects.create(run=run, chunks=chunks, truncated=reason == "output_limit")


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


def publish(run, reason, chunks, deadline):
    with locked(run.repo) as work:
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
            if owned(run).filter(cancel_requested=True).exists():
                finish(run, "cancelled", "cancelled", () if denied or stale else chunks)
            elif denied or stale:
                finish(run, *(denied or stale))
            else:
                finish(run, "failed" if reason else "success", reason, chunks)


def execute(run, deadline, chunks):
    path = workspace(run)
    try:
        path.mkdir(mode=0o700)
        run.workspace = identity(path)
        update(run, workspace=run.workspace)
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
        step = run.steps[index]
        step["status"] = "running"
        update(
            run,
            steps=run.steps,
            unit=unit,
            cgroup=cgroup,
            step_index=index,
            launch="pending",
            invocation=None,
        )
        started = time.monotonic()
        output = bytearray()
        try:
            code = sandbox.execute(
                run, path, command, deadline - 7, authorize, check, output, capacity
            )
            step["exit_code"] = code if code >= 0 else None
            reason = "exit" if code else None
        except sandbox.Stopped as error:
            reason = error.reason
        finally:
            sandbox.cleanup(run, deadline - 5)
        step["duration_ms"] = int((time.monotonic() - started) * 1000)
        step["status"] = "cancelled" if reason == "cancelled" else "failed" if reason else "success"
        chunks.append(dict(step=step["name"], text=output.decode(errors="replace")))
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
    chunks = []
    try:
        try:
            reason = execute(run, deadline, chunks)
        except sandbox.Stopped as error:
            reason = error.reason
        remove(run)
        publish(run, reason, chunks, deadline)
    except (Problem, OSError, DatabaseError, sandbox.Uncertain):
        uncertain(run)
    return run


def reconcile(repo, cancel_waiting):
    run = Run.objects.filter(repo=repo, status__in=EXECUTING).first()
    if run:
        try:
            sandbox.cleanup(run, time.monotonic() + 8)
            remove(run)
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
    ids = RunLog.objects.filter(
        run__repo=repo, run__finished_at__lte=timezone.now() - admission.RETENTION
    ).values("run_id")[:64]
    RunLog.objects.filter(run_id__in=ids).delete()
