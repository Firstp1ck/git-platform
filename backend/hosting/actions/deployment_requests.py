"""Deployment requests to an environment's receiver (M7f1).

An environment may name an operator destination as its receiver. When a deployment job of that
environment succeeds, the transaction that records the success also writes one request: the
destination's name, generation and revision from the environment revision the job ran under, and
a body fixed at that moment (deployment ID, repository, environment, commit, ref, run, attempt,
job and the digests of the job's own artifacts).

`manage.py deliver_deployments` sends pending requests in bounded batches with the webhook
transport (`receiver.send`), signed with the destination's key and the deployment ID as
`X-GP-Delivery` and idempotency key. A 2xx accepts the request and a 4xx other than 408 or 429
rejects it. Any other answer, a timeout, a transport error or an interrupted attempt leaves it
`unresolved`: the receiver may have acted, so nothing is sent again blindly. Until a request is
accepted, rejected or stopped, later jobs naming the environment are held (`environments.held`).

Reconciliation with the receiver and administrator resolution of unresolved requests are M7f2;
until then an unresolved request holds its environment.
"""

import json
import time
from dataclasses import dataclass

from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .. import destinations, receiver
from ..delivery import result_transaction
from ..management.locks import exclusive
from ..models import (
    ACTION_DEPLOYMENT_REQUEST_HOLDING,
    ActionDeployment,
    ActionDeploymentAttempt,
    ActionDeploymentRequest,
    ActionEnvironment,
    ActionEnvironmentSnapshot,
    RunArtifact,
)
from . import admission, environments

EVENT = "deployment.requested"
BATCH_SECONDS = 60
COMMIT_RESERVE = 1
# Runs that ended this way asked for no further effects.
STOPPED_ATTEMPTS = ("cancelled", "invalidated", "rejected")


def _artifacts(job_id, *, live_at=None):
    rows = RunArtifact.objects.filter(
        reservation__job_id=job_id, reservation__state="finalized", purged=False
    ).order_by("filename")
    if live_at is not None:
        rows = rows.filter(expires_at__gt=live_at)
    return [
        {"name": name, "digest": digest, "size": size}
        for name, digest, size in rows.values_list("filename", "sha256", "size")
    ]


def intend(job, now):
    """Record the request for `job`'s deployment if the environment revision it ran under named a
    receiver. Call in the transaction that ends the job as succeeded, before that update; the
    database refuses the success otherwise (migration 0048)."""
    deployment = (
        ActionDeployment.objects.select_related("repo__owner", "job__attempt").filter(job_id=job.pk).first()
    )
    if deployment is None:
        return None
    snapshot = ActionEnvironmentSnapshot.objects.filter(
        environment_pk=deployment.environment_pk, revision=deployment.revision
    ).first()
    if snapshot is None or snapshot.receiver is None:
        return None
    attempt = deployment.job.attempt
    body = {
        "event": EVENT,
        "deployment_id": deployment.pk,
        "repository": {"id": deployment.repo_id, "name": f"{deployment.repo.owner.username}/{deployment.repo.name}"},
        "environment": deployment.environment_name,
        "commit": deployment.sha,
        "ref": deployment.ref,
        "run_id": attempt.run_id,
        "attempt": attempt.attempt_number,
        "job": deployment.job.job_id,
        "artifacts": _artifacts(job.pk),
    }
    return ActionDeploymentRequest.objects.create(
        repo_id=deployment.repo_id,
        deployment=deployment,
        environment_pk=deployment.environment_pk,
        environment_key=deployment.environment_key,
        destination=snapshot.receiver,
        destination_generation=snapshot.receiver_generation,
        destination_revision=snapshot.receiver_revision,
        body=json.dumps(body, sort_keys=True, separators=(",", ":")),
        created_at=now,
    )


# --------------------------------------------------------------------------- sending


@dataclass(frozen=True)
class Outgoing:
    """What `receiver.request` reads from a row: the body and the delivery header value."""

    body: str
    delivery: int


def outcome_of(status):
    if 200 <= status <= 299:
        return "accepted"
    if 400 <= status <= 499 and status not in (408, 429):
        return "rejected"
    return "uncertain"


def _rows(repo_id):
    return ActionDeploymentRequest.objects.filter(repo_id=repo_id)


def recover(repo_id, now):
    """End attempts a killed or interrupted sender left open. The request may have reached the
    receiver, so it becomes unresolved rather than pending."""
    count = 0
    for row in _rows(repo_id).filter(state="sending"):
        count += ActionDeploymentAttempt.objects.filter(
            request=row, number=row.attempt_count, outcome="sending"
        ).update(outcome="interrupted", finished_at=now)
    return count


def _next(repo_id, skip):
    """The oldest pending request whose environment has no earlier request still open, so a later
    deployment never overtakes an earlier one the receiver has not settled."""
    earlier = ActionDeploymentRequest.objects.filter(
        repo_id=OuterRef("repo_id"),
        environment_key=OuterRef("environment_key"),
        id__lt=OuterRef("id"),
        state__in=ACTION_DEPLOYMENT_REQUEST_HOLDING,
    )
    return (
        _rows(repo_id)
        .filter(state="pending")
        .exclude(Exists(earlier))
        .exclude(pk__in=skip)
        .select_related("deployment__job__attempt__graph", "deployment__gate")
        .order_by("pk")
        .first()
    )


def refusal(row, target, now):
    """Why `row` may no longer be sent, or None. Checked in the transaction that writes the
    attempt, immediately before the send."""
    if not environments.accepts_deployments(target) or (target.generation, target.revision) != (
        row.destination_generation,
        row.destination_revision,
    ):
        return "receiver_changed"
    job = row.deployment.job
    attempt = job.attempt
    if attempt.status in STOPPED_ATTEMPTS or attempt.graph.cancel_requested_at is not None:
        return "run_stopped"
    env = ActionEnvironment.objects.filter(pk=row.environment_pk, repo_id=row.repo_id).first()
    if env is None or (env.receiver, env.receiver_generation, env.receiver_revision) != (
        row.destination,
        row.destination_generation,
        row.destination_revision,
    ):
        return "environment_changed"
    if environments.approval_refusal(job, row.deployment.gate, env, now):
        return "environment_changed"
    if not admission.revalidate_attempt(attempt, allow_active=True, for_delivery=True):
        return "authority_revoked"
    if _artifacts(job.pk, live_at=now) != json.loads(row.body)["artifacts"]:
        return "artifact_unavailable"
    return None


def _ready():
    configuration = destinations.configuration()
    if configuration[0] != "ready":
        raise CommandError("Deployment delivery paused. Check the destination configuration.")
    return configuration[1]


def admit(repo_id, skip, deadline):
    """Write the next attempt, or stop a request that may no longer go out. Returns None when
    nothing is due, () after a stop, or (request, number, target) to send after the commit."""
    with transaction.atomic():
        row = _next(repo_id, skip)
        if row is None:
            return None
        targets = _ready()
        target = targets.get(row.destination)
        now = timezone.now()
        reason = refusal(row, target, now)
        if reason is not None:
            stopped = _rows(repo_id).filter(pk=row.pk, state="pending", attempt_count=0).update(
                state="stopped", reason=reason, resolved_at=now
            )
            if stopped != 1:
                raise CommandError("Deployment request changed. Check its history.")
            return ()
        if time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE > deadline:
            return None
        number = row.attempt_count + 1
        ActionDeploymentAttempt.objects.create(request=row, number=number, started_at=now)
        return row, number, target


def finish(row, number, outcome, status):
    changed = ActionDeploymentAttempt.objects.filter(
        request=row,
        number=number,
        outcome="sending",
        request__state="sending",
        request__attempt_count=number,
    ).update(outcome=outcome, http_status=status, finished_at=timezone.now())
    if changed != 1:
        raise CommandError("Deployment attempt changed. Check the request history.")


def transmit(target, row):
    """Send one request. Never inside a transaction: a rolled-back attempt row must not stand
    beside an effect the receiver already took."""
    # Mirrors atomic(durable=True): only TestCase's own wrapper transactions are tolerated.
    if connection.atomic_blocks and not connection.atomic_blocks[-1]._from_testcase:
        raise RuntimeError("Deployment requests are never sent inside a database transaction.")
    try:
        status = receiver.send(target, Outgoing(row.body, row.deployment_id))
    except TimeoutError:
        return "timeout", None
    except OSError:
        return "transport", None
    return outcome_of(status), status


def deliver(repo_id, limit):
    """Send up to `limit` due requests of one repository within BATCH_SECONDS. Returns the count."""
    deadline = time.monotonic() + BATCH_SECONDS
    with exclusive(repo_id, kind="deployments"):
        with transaction.atomic():
            recover(repo_id, timezone.now())
        _ready()
        sent = 0
        skip = set()
        while sent < limit and time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE <= deadline:
            admitted = admit(repo_id, skip, deadline)
            if admitted is None:
                break
            if not admitted:
                continue
            row, number, target = admitted
            skip.add(row.pk)
            outcome, status = transmit(target, row)
            sent += 1
            # A known result must not be lost to a busy database, or the request would end
            # unresolved; recording it may use one attempt's time past the batch.
            with result_transaction(max(deadline, time.monotonic() + receiver.ATTEMPT_SECONDS)):
                finish(row, number, outcome, status)
        return sent
