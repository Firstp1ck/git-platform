"""Concurrency groups: at most one run or job holds a repository group at a time.

A workflow-level `concurrency:` gives the attempt one slot (`job` null); a job-level one gives each
matrix cell its own slot. Groups compare case-insensitively and are shared by both levels. The
holder keeps the group until its owner is terminal, which for a job means after cleanup.

Waiting follows the group's `queue` mode:

- `single` (the default): one pending slot. A newer arrival replaces it, and the replaced run or
  job is cancelled with `concurrency_replaced`.
- `max`: up to MAX_PENDING_PER_GROUP pending slots, promoted in arrival order. An arrival past the
  bound is refused with `concurrency_queue_full`.

`cancel-in-progress` also cancels the holder (`concurrency_cancelled`); it cannot be combined with
`queue: max`. A pending slot waits at most CONCURRENCY_MAX_WAIT_SECONDS before the reconciler
cancels its owner with `concurrency_wait_timeout`.

Every function here runs inside the caller's transaction.
"""

import hashlib
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from ..models import ActionConcurrency, ActionEnvironmentGate
from . import graph

MAX_PENDING_PER_GROUP = 100
CONCURRENCY_MAX_WAIT_SECONDS = 6 * 3600
QUEUES = ("single", "max")


def group_key(group):
    return hashlib.sha256(group.casefold().encode("utf-8")).hexdigest()


def workflow_slot(attempt):
    return ActionConcurrency.objects.filter(attempt=attempt, job__isnull=True).first()


def _owner_terminal(slot):
    if slot.attempt.status in graph.TERMINAL_ATTEMPT:
        return True
    return slot.job_id is not None and slot.job.status in graph.TERMINAL_JOB


def _finish_slot(slot, status, reason, now):
    slot.status = status
    slot.reason = reason
    slot.finished_at = now
    slot.save(update_fields=["status", "reason", "finished_at"])


def cancel_slot(slot, reason, now):
    """End a pending slot without cancelling its owner."""
    _finish_slot(slot, "cancelled", reason, now)


def _cancel_owner(slot, now, reason):
    """Cancel the run or the job that owns a slot, and advance its graph after the commit."""
    if slot.job_id is None:
        graph.request_run_cancel(slot.attempt, now, reason=reason)
    else:
        graph.cancel_job(slot.job, now, reason)
    graph.refresh_attempt(slot.attempt)
    attempt_id = slot.attempt_id
    transaction.on_commit(lambda: graph.advance_quietly(attempt_id))


def reserve(attempt, job, spec, now=None):
    """Place an attempt (job None) or a job in the group of an evaluated `concurrency` spec.

    `spec` is {"group", "cancel_in_progress", "queue"} from evaluate.mjs. Returns the new slot:
    holding, pending, or cancelled when a `queue: max` group is full. Other runs and jobs may be
    cancelled here as the spec demands.
    """
    now = now or timezone.now()
    group = str(spec["group"])
    queue = spec.get("queue") or "single"
    cancel_in_progress = bool(spec.get("cancel_in_progress"))
    if queue not in QUEUES or (cancel_in_progress and queue == "max") or not 0 < len(group) <= 400:
        raise ValueError("invalid concurrency spec")
    key = group_key(group)
    same_group = ActionConcurrency.objects.select_related("attempt", "job").filter(
        repo_id=attempt.repo_id, group_key=key
    )
    fields = {
        "repo_id": attempt.repo_id,
        "group_key": key,
        "group": group,
        "attempt": attempt,
        "job": job,
        "queue": queue,
        "cancel_in_progress": cancel_in_progress,
    }

    pending = list(same_group.filter(status="pending").order_by("id"))
    if queue == "max":
        if len(pending) >= MAX_PENDING_PER_GROUP:
            return ActionConcurrency.objects.create(
                **fields, status="cancelled", reason="concurrency_queue_full", finished_at=now
            )
    else:
        # Slots are cancelled before their owners, so promotions triggered by those owners
        # finishing never pick a replaced slot.
        for slot in pending:
            _finish_slot(slot, "cancelled", "concurrency_replaced", now)
        for slot in pending:
            _cancel_owner(slot, now, "concurrency_replaced")
        pending = []
    if cancel_in_progress:
        holder = same_group.filter(status="holding").first()
        if holder is not None:
            _cancel_owner(holder, now, "concurrency_cancelled")

    if pending or same_group.filter(status="holding").exists():
        return ActionConcurrency.objects.create(**fields, status="pending", reason="concurrency_pending")
    return ActionConcurrency.objects.create(
        **fields, status="holding", reason="acquired", acquired_at=now
    )


def holds_group(attempt, spec):
    """Whether the attempt's own workflow slot holds the group a job-level spec names."""
    slot = workflow_slot(attempt)
    return slot is not None and slot.status == "holding" and slot.group_key == group_key(str(spec["group"]))


def promote(repo_id, key, now=None):
    """Give a free group to its oldest pending slot whose owner can still run."""
    now = now or timezone.now()
    same_group = ActionConcurrency.objects.select_related("attempt", "job").filter(
        repo_id=repo_id, group_key=key
    )
    if same_group.filter(status="holding").exists():
        return None
    for slot in same_group.filter(status="pending").order_by("id"):
        if _owner_terminal(slot):
            _finish_slot(slot, "cancelled", "owner_finished", now)
            continue
        slot.status = "holding"
        slot.reason = "acquired"
        slot.acquired_at = now
        slot.save(update_fields=["status", "reason", "acquired_at"])
        if slot.job_id is None:
            attempt_id = slot.attempt_id
            transaction.on_commit(lambda: graph.advance_quietly(attempt_id))
        else:
            graph.refresh_attempt(slot.attempt)
        return slot
    return None


def release_finished(attempt, now=None):
    """Release the attempt's held slots whose owner is terminal and drop pending ones; then
    promote the next slot of each affected group."""
    now = now or timezone.now()
    keys = set()
    slots = ActionConcurrency.objects.select_related("attempt", "job").filter(
        attempt=attempt, status__in=("pending", "holding")
    )
    for slot in slots:
        if not _owner_terminal(slot):
            continue
        if slot.status == "holding":
            _finish_slot(slot, "released", "released", now)
        else:
            _finish_slot(slot, "cancelled", "owner_finished", now)
        keys.add(slot.group_key)
    for key in sorted(keys):
        promote(attempt.repo_id, key, now)


def has_pending(attempt):
    return ActionConcurrency.objects.filter(attempt=attempt, status="pending").exists()


def acquired_at(job):
    """When the job's own group slot was acquired, or None without a held slot."""
    return (
        ActionConcurrency.objects.filter(job=job, status="holding")
        .values_list("acquired_at", flat=True)
        .first()
    )


def run_started_at(attempt):
    """Start of the run's overall deadline: the latest of its creation, when it acquired its
    workflow group, and when an environment gate in it last released a job it held.

    Waiting for a workflow-level group does not use up `run_timeout_seconds`; waiting for a
    job-level group does, as the run is already executing. An approval may take days, so each
    release gives the run a fresh deadline; the 30-day approval expiry bounds every wait.
    """
    started = attempt.created_at
    acquired = (
        ActionConcurrency.objects.filter(attempt=attempt, job__isnull=True, acquired_at__isnull=False)
        .values_list("acquired_at", flat=True)
        .first()
    )
    # Only gates that held their job count: one with no reviewers and no timer released at once.
    released = (
        ActionEnvironmentGate.objects.filter(job__attempt=attempt, status="approved")
        .filter(Q(needs_review=True) | Q(release_at__gt=F("created_at")))
        .aggregate(timer=Max("release_at"), decision=Max("decided_at"))
    )
    for moment in (acquired, released["timer"], released["decision"]):
        if moment is not None and moment > started:
            started = moment
    return started


def sweep(*, repo=None, limit=32, now=None):
    """Reconciler pass: time out long waits, release slots of finished owners, and promote free
    groups. Returns the number of slots changed, at most `limit`."""
    now = now or timezone.now()
    done = 0
    base = ActionConcurrency.objects.select_related("attempt", "job")
    if repo is not None:
        base = base.filter(repo=repo)

    cutoff = now - timedelta(seconds=CONCURRENCY_MAX_WAIT_SECONDS)
    for slot in base.filter(status="pending", created_at__lte=cutoff).order_by("id")[:limit]:
        with transaction.atomic():
            fresh = base.filter(pk=slot.pk, status="pending").first()
            if fresh is None:
                continue
            _finish_slot(fresh, "cancelled", "concurrency_wait_timeout", now)
            _cancel_owner(fresh, now, "concurrency_wait_timeout")
            done += 1

    # Select finished owners in SQL so older live holders cannot crowd an orphan out of the scan.
    orphans = base.filter(status="holding").filter(
        Q(attempt__status__in=graph.TERMINAL_ATTEMPT) | Q(job__status__in=graph.TERMINAL_JOB)
    )
    for slot in orphans.order_by("id")[:limit]:
        if done >= limit:
            return done
        with transaction.atomic():
            fresh = base.filter(pk=slot.pk, status="holding").first()
            if fresh is None or not _owner_terminal(fresh):
                continue
            _finish_slot(fresh, "released", "released", now)
            promote(fresh.repo_id, fresh.group_key, now)
            done += 1

    heads = (
        base.filter(status="pending").order_by("repo_id", "group_key").values_list("repo_id", "group_key").distinct()
    )
    for repo_id, key in list(heads[: limit * 4]):
        if done >= limit:
            break
        with transaction.atomic():
            if promote(repo_id, key, now) is not None:
                done += 1
    return done
