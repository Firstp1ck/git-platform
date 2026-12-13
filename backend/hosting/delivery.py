"""Durable attempt admission, completion and offline recovery."""

import fcntl
import os
import stat
import time
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone

from . import destinations, receiver
from .integrations import WINDOW, authorized_hook, retire
from .models import Delivery, DeliveryAttempt, Repository

BACKOFF = (30, 120, 600)
BATCH_SECONDS = 60
COMMIT_RESERVE = 1


@contextmanager
def exclusive(repo_id):
    path = settings.DATA / f".delivery-{repo_id}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb"):
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise CommandError("Unsafe delivery lock.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CommandError(f"Repository {repo_id} delivery is busy. Try again.") from None
        yield


def rows(repo_id):
    return Delivery.objects.filter(hook__repo_id=repo_id).select_related("hook__repo__owner")


def allowed(row, configuration):
    hook = row.hook
    if not authorized_hook(hook.repo, hook):
        return False
    state, targets = configuration
    # An unreadable file is not evidence that the recipient changed.
    return state != "ready" or (hook.name in targets and targets[hook.name].matches(hook))


def finish(row, number, outcome, status, configuration):
    now = timezone.now()
    retry_at = None
    if outcome == "accepted":
        result = "delivered"
    elif not allowed(row, configuration):
        result = "stopped"
    elif (
        number <= len(BACKOFF)
        and (status is None or status in (408, 429) or status >= 500)
        and now + timedelta(seconds=BACKOFF[number - 1]) < row.occurred_at + WINDOW
    ):
        result = "waiting"
        retry_at = now + timedelta(seconds=BACKOFF[number - 1])
    else:
        result = "failed"
    changed = DeliveryAttempt.objects.filter(
        delivery=row,
        number=number,
        outcome="sending",
        delivery__status="sending",
        delivery__attempt_count=number,
    ).update(outcome=outcome, http_status=status, finished_at=now, result=result, retry_at=retry_at)
    if changed != 1:
        raise CommandError("Delivery attempt changed. Check the delivery history.")


def recover(repo_id, configuration):
    sending = list(rows(repo_id).filter(status="sending"))
    for row in sending:
        finish(row, row.attempt_count, "interrupted", None, configuration)
    return len(sending)


def disarm(repo_id):
    with exclusive(repo_id), transaction.atomic():
        repo = Repository.objects.get(pk=repo_id)
        hooks = list(repo.subscription_set.filter(removed=False))
        pending = rows(repo_id).filter(status__in=("waiting", "sending")).count()
        for hook in hooks:
            retire(repo, None, hook)
        interrupted = recover(repo_id, ("absent", {}))
        return len(hooks), pending, interrupted


def require_ready(configuration):
    if configuration[0] != "ready":
        raise CommandError("Delivery paused. Check the destination configuration.")


def admit(repo_id, skip, deadline):
    with transaction.atomic():
        due = (
            rows(repo_id)
            .filter(status="waiting", next_at__lte=timezone.now())
            .exclude(hook_id__in=skip)
        )
        row = due.order_by("next_at", "pk").first()
        if not row:
            return None
        configuration = destinations.configuration()
        require_ready(configuration)
        now = timezone.now()
        if not allowed(row, configuration):
            row.status = "stopped"
        elif now >= row.occurred_at + WINDOW:
            row.status = "failed"
        else:
            if time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE > deadline:
                return None
            attempt = row.attempts.create(number=row.attempt_count + 1, started_at=now)
            return row, attempt.number, configuration[1][row.hook.name]
        row.next_at = None
        row.save(update_fields=["status", "next_at"])
        return ()


@contextmanager
def result_transaction(deadline):
    # Losing a known result can cause a second transmission. BEGIN IMMEDIATE
    # can wait on writers and COMMIT on readers. Share the remaining time.
    with connection.cursor() as cursor:

        def remaining():
            wait_ms = max(0, int((deadline - time.monotonic()) * 1000))
            cursor.execute(f"PRAGMA busy_timeout={wait_ms}")

        original = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
        remaining()
        try:
            with transaction.atomic():
                yield
                remaining()
        finally:
            cursor.execute(f"PRAGMA busy_timeout={original}")


def deliver(repo_id, limit):
    deadline = time.monotonic() + BATCH_SECONDS
    with exclusive(repo_id):
        with transaction.atomic():
            configuration = destinations.configuration()
            recover(repo_id, configuration)
        require_ready(configuration)
        sent = 0
        skip = set()
        while (
            sent < limit
            and time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE <= deadline
        ):
            admitted = admit(repo_id, skip, deadline)
            if admitted is None:
                break
            if not admitted:
                continue
            row, number, target = admitted
            # A delayed commit may exhaust the batch or delivery window.
            if (
                time.monotonic() + receiver.ATTEMPT_SECONDS > deadline
                or timezone.now() >= row.occurred_at + WINDOW
            ):
                with transaction.atomic():
                    finish(
                        rows(repo_id).get(pk=row.pk),
                        number,
                        "interrupted",
                        None,
                        destinations.configuration(),
                    )
                break
            status = None
            try:
                status = receiver.send(target, row)
                outcome = "accepted" if status < 300 else "rejected"
            except TimeoutError:
                outcome = "timeout"
            except OSError:
                outcome = "transport"
            if status is None:
                skip.add(row.hook_id)
            sent += 1
            with result_transaction(deadline):
                current = rows(repo_id).get(pk=row.pk)
                configuration = destinations.configuration()
                finish(current, number, outcome, status, configuration)
            require_ready(configuration)
        return sent
