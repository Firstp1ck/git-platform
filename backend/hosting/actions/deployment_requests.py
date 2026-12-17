"""Deployment requests to an environment's receiver (M7f1, M7f2).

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

Each run of the command also asks the pinned receiver about every unresolved request once, with a
signed `GET {path}/{deployment_id}` (`receiver.query`). 200 with `{"state": "accepted"}` or
`{"state": "rejected"}` settles the request. 404 means the receiver never recorded it: the same
body goes out again under the same ID, after the same fresh checks as a first send, up to
ACTION_DEPLOYMENT_ATTEMPTS attempts; if those checks fail, the request stops unsent. Any other
answer keeps it unresolved. After the last attempt only an administrator's audited resolution
(`resolve`) settles what the receiver does not.

A destination with `"deployment_proof": true` (M7f3) gets a fresh signed proof with every POST,
first or resent (`deployment_proof`). It is prepared after the fresh checks and before the
attempt is written; when no proof can be signed the request stays as it was, no attempt is spent,
other environments are still served and the command then fails with the reason. Queries and
destinations without the setting never load the deployment keys.

Each environment's oldest open request is its head; later requests wait behind it. The command
serves heads least recently served first, so a slow receiver cannot starve other environments.
"""

import json
import time
from dataclasses import dataclass, field

from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .. import destinations, receiver
from ..api import unique_fields
from ..delivery import result_transaction
from ..errors import Problem, invalid, missing
from ..management.locks import exclusive
from ..membership import log
from ..models import (
    ACTION_DEPLOYMENT_ATTEMPTS,
    ACTION_DEPLOYMENT_REQUEST_HOLDING,
    ACTION_DEPLOYMENT_RESOLUTIONS,
    ActionDeployment,
    ActionDeploymentAttempt,
    ActionDeploymentRequest,
    ActionDeploymentResolution,
    ActionEnvironment,
    ActionEnvironmentSnapshot,
    RunArtifact,
)
from . import admission, deployment_proof, deployments, environments

EVENT = "deployment.requested"
BATCH_SECONDS = 60
COMMIT_RESERVE = 1
# Runs that ended this way asked for no further effects.
STOPPED_ATTEMPTS = ("cancelled", "invalidated", "rejected")
COMMENT_LENGTH = 1000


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
    """What `receiver.request` reads from a row: the body, the delivery header value and, for a
    destination that opted in, the proof text."""

    body: str
    delivery: int
    proof: str | None = field(default=None, repr=False)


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


def _open_heads(repo_id, states):
    """Requests in `states` whose environment has no earlier request still open, so a later
    deployment never overtakes an earlier one the receiver has not settled."""
    earlier = ActionDeploymentRequest.objects.filter(
        repo_id=OuterRef("repo_id"),
        environment_key=OuterRef("environment_key"),
        id__lt=OuterRef("id"),
        state__in=ACTION_DEPLOYMENT_REQUEST_HOLDING,
    )
    return (
        _rows(repo_id)
        .filter(state__in=states)
        .exclude(Exists(earlier))
        .select_related("deployment__job__attempt__graph", "deployment__gate")
    )


def _next(repo_id, skip, pk=None):
    """The oldest pending head, or the pending head `pk`."""
    rows = _open_heads(repo_id, ("pending",)).exclude(pk__in=skip)
    if pk is not None:
        rows = rows.filter(pk=pk)
    return rows.order_by("pk").first()


def _heads(repo_id, served_environments):
    """Heads of unserved environments, least recently served first: a pending one by
    when it was written, an unresolved one by its last send or check."""
    rows = list(
        _open_heads(repo_id, ("pending", "unresolved")).exclude(environment_key__in=served_environments)
    )
    counts = {row.pk: row.attempt_count for row in rows if row.state == "unresolved"}
    last = {
        attempt.request_id: attempt
        for attempt in ActionDeploymentAttempt.objects.filter(request_id__in=counts)
        if attempt.number == counts[attempt.request_id]
    }

    def served(row):
        attempt = last.get(row.pk)
        if attempt is None:
            return row.created_at
        return max(filter(None, (attempt.started_at, attempt.finished_at, attempt.checked_at)))

    return sorted(rows, key=lambda row: (served(row), row.pk))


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


def _resendable(repo_id, resend):
    """The unresolved request of `resend` = (pk, attempt count, checks) if its last attempt's
    latest check is still the `absent` answer this command just recorded, else None."""
    pk, count, checks = resend
    if count >= ACTION_DEPLOYMENT_ATTEMPTS:
        return None
    row = (
        _open_heads(repo_id, ("unresolved",))
        .filter(pk=pk, attempt_count=count)
        .first()
    )
    fresh = ActionDeploymentAttempt.objects.filter(
        request_id=pk, number=count, checks=checks, check_outcome="absent"
    ).exists()
    return row if fresh else None


def admit(repo_id, skip, deadline, *, pk=None, resend=None):
    """Write the next attempt, or stop a request that may no longer go out. Returns None when
    nothing is due, () after a stop, or (request, number, target, proof) to send after the
    commit; proof is None unless the destination opted in. Raises `deployment_proof.Unavailable`,
    with nothing written, when an opted-in destination's proof cannot be signed.

    Without `resend` this is the first send of the oldest pending head (or of head `pk`). With
    `resend` = (pk, attempt count, checks) it is the next send of an unresolved request whose
    receiver just answered that it never recorded the request; a refusal then stops it, since the
    receiver confirmed it took no effect."""
    with transaction.atomic():
        row = _next(repo_id, skip, pk) if resend is None else _resendable(repo_id, resend)
        if row is None:
            return None
        targets = _ready()
        target = targets.get(row.destination)
        now = timezone.now()
        reason = refusal(row, target, now)
        if reason is not None:
            state = "pending" if resend is None else "unresolved"
            stopped = _rows(repo_id).filter(pk=row.pk, state=state, attempt_count=row.attempt_count).update(
                state="stopped", reason=reason, resolved_at=now
            )
            if stopped != 1:
                raise CommandError("Deployment request changed. Check its history.")
            return ()
        if time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE > deadline:
            return None
        proof = deployment_proof.prepare(row, target, now) if target.deployment_proof else None
        number = row.attempt_count + 1
        ActionDeploymentAttempt.objects.create(request=row, number=number, started_at=now)
        return row, number, target, proof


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


def _outside_transaction():
    # Mirrors atomic(durable=True): only TestCase's own wrapper transactions are tolerated.
    if connection.atomic_blocks and not connection.atomic_blocks[-1]._from_testcase:
        raise RuntimeError("Deployment requests are never sent inside a database transaction.")


def transmit(target, row, proof=None):
    """Send one request, with `proof` when the destination opted in. Never inside a transaction:
    a rolled-back attempt row must not stand beside an effect the receiver already took."""
    _outside_transaction()
    if target.deployment_proof != (proof is not None):
        raise RuntimeError("A deployment proof goes exactly to the destinations that opted in.")
    try:
        status = receiver.send(target, Outgoing(row.body, row.deployment_id, proof and proof.token))
    except TimeoutError:
        return "timeout", None
    except OSError:
        return "transport", None
    return outcome_of(status), status


# --------------------------------------------------------------------------- reconciliation


def check_of(status, body):
    """What a ledger answer means: `accepted` or `rejected` from a 200 naming that state,
    `absent` for 404, `invalid` for any other 200 and `uncertain` for any other status."""
    if status == 404:
        return "absent"
    if status != 200:
        return "uncertain"
    if body is None:
        return "invalid"
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeDecodeError, ValueError, RecursionError, Problem):
        return "invalid"
    state = data.get("state") if isinstance(data, dict) else None
    return state if state in ("accepted", "rejected") else "invalid"


def ask(target, row):
    """Query the receiver's ledger for `row`. Returns (check outcome, HTTP status or None); the
    reply itself is never kept."""
    _outside_transaction()
    try:
        status, body = receiver.query(target, row.deployment_id)
    except TimeoutError:
        return "timeout", None
    except OSError:
        return "transport", None
    return check_of(status, body), status


def pinned(row, target):
    """Whether `target` is still the destination `row` was written for."""
    return environments.accepts_deployments(target) and (target.generation, target.revision) == (
        row.destination_generation,
        row.destination_revision,
    )


def record_check(row, outcome, status):
    """Record the receiver's answer on the request's last attempt. Returns the attempt's new check
    count, or None when the request is no longer the unresolved one that was asked about (an
    administrator resolved it meanwhile)."""
    with transaction.atomic():
        attempt = ActionDeploymentAttempt.objects.filter(
            request_id=row.pk,
            number=row.attempt_count,
            request__state="unresolved",
            request__attempt_count=row.attempt_count,
        ).first()
        if attempt is None:
            return None
        now = max(filter(None, (timezone.now(), attempt.finished_at, attempt.checked_at)))
        changed = ActionDeploymentAttempt.objects.filter(pk=attempt.pk, checks=attempt.checks).update(
            checks=attempt.checks + 1, checked_at=now, check_outcome=outcome, check_status=status
        )
        return attempt.checks + 1 if changed == 1 else None


def _send(target, row, number, proof, deadline):
    outcome, status = transmit(target, row, proof)
    # A known result must not be lost to a busy database, or the request would end
    # unresolved; recording it may use one attempt's time past the batch.
    with result_transaction(max(deadline, time.monotonic() + receiver.ATTEMPT_SECONDS)):
        finish(row, number, outcome, status)


def _due(deadline):
    return time.monotonic() + receiver.ATTEMPT_SECONDS + COMMIT_RESERVE <= deadline


def deliver(repo_id, limit):
    """Serve each environment's head request at most once within BATCH_SECONDS, sending at most
    `limit` requests: a pending head is sent, an unresolved one is checked and, after a definitive
    404, sent again. Returns (requests sent, receiver checks). When a proof could not be signed
    for some request, raises CommandError with the reason after the batch."""
    deadline = time.monotonic() + BATCH_SECONDS
    with exclusive(repo_id, kind="deployments"):
        with transaction.atomic():
            recover(repo_id, timezone.now())
        _ready()
        sent = checked = withheld = 0
        reason = None
        served_environments = set()
        while sent < limit and _due(deadline):
            heads = _heads(repo_id, served_environments)
            if not heads:
                break
            row = heads[0]
            served_environments.add(row.environment_key)
            if row.state == "pending":
                try:
                    admitted = admit(repo_id, (), deadline, pk=row.pk)
                except deployment_proof.Unavailable as error:
                    withheld, reason = withheld + 1, error.detail
                    continue
                if admitted:
                    _send(admitted[2], admitted[0], admitted[1], admitted[3], deadline)
                    sent += 1
                continue
            target = _ready().get(row.destination)
            if not pinned(row, target):
                # Only the receiver the request went to can answer for it; keep holding.
                continue
            outcome, status = ask(target, row)
            checked += 1
            checks = record_check(row, outcome, status)
            if checks is None or outcome != "absent":
                continue
            try:
                admitted = admit(repo_id, (), deadline, resend=(row.pk, row.attempt_count, checks))
            except deployment_proof.Unavailable as error:
                # The 404 stays recorded; the next run asks the ledger again before any send.
                withheld, reason = withheld + 1, error.detail
                continue
            if admitted:
                _send(admitted[2], admitted[0], admitted[1], admitted[3], deadline)
                sent += 1
        if withheld:
            raise CommandError(
                f"Deployment proof unavailable: {reason} {withheld} request(s) wait unsent without "
                f"spending an attempt; this run sent {sent} and made {checked} receiver checks."
            )
        return sent, checked


# --------------------------------------------------------------------------- administrator resolution


def resolve(repo, user, deployment_id, state, comment, attempts):
    """Settle a request the receiver left unresolved after its last attempt, as `state`. Run in
    the request's write transaction after authorization. `attempts` must name the request's
    current attempt count, which binds the decision to the request the administrator reviewed."""
    if state not in ACTION_DEPLOYMENT_RESOLUTIONS:
        raise invalid("state is accepted or rejected.")
    if not comment.strip() or len(comment) > COMMENT_LENGTH or "\x00" in comment:
        raise invalid(f"A resolution needs a comment of at most {COMMENT_LENGTH} characters.")
    if attempts != str(ACTION_DEPLOYMENT_ATTEMPTS):
        raise invalid(f"attempts must be {ACTION_DEPLOYMENT_ATTEMPTS}, the attempt limit.")
    row = ActionDeploymentRequest.objects.filter(repo=repo, deployment_id=deployment_id).first()
    if row is None:
        if not ActionDeployment.objects.filter(repo=repo, pk=deployment_id).exists():
            raise missing()
        raise Problem(409, "actions_deployment_not_resolvable", "This deployment has no receiver request.")
    last = ActionDeploymentAttempt.objects.filter(request=row, number=row.attempt_count).first()
    if (
        row.state != "unresolved"
        or row.attempt_count != ACTION_DEPLOYMENT_ATTEMPTS
        or last is None
        or last.outcome == "sending"
    ):
        raise Problem(
            409,
            "actions_deployment_not_resolvable",
            "Only a request still unresolved after its last attempt can be resolved; reload the deployment.",
        )
    ActionDeploymentResolution.objects.create(
        request=row, state=state, comment=comment, actor=user, created_at=timezone.now()
    )
    log(repo, user, "Resolve Actions deployment request", f"{deployment_id} {state}")
    return deployments.detail(repo, deployment_id)
