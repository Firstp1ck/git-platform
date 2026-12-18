"""Deployment records of jobs that name an environment.

A gated job records one deployment unless it sets `deployment: false`. The record copies the
gate's environment, revision and binding digest, the run's commit and ref and the attempt's actor;
only the URL the job reports is added later. The status history is derived from the gate, the job
and its claims, which are already immutable once written, plus statuses the job posts through the
compatibility API. Deriving it means every path that ends a job (results, cancellation, the
reconciler, decisions, invalidation) produces the right end state without its own hook.

When the environment names a receiver, the deployment also shows its request (M7f): the state,
every attempt with the receiver's latest ledger answer, and an administrator's resolution. The
history gains `pending` when the request is written and the receiver's outcome when it settles.
The destination's address, path and key never appear.
"""

import re
from urllib.parse import urlsplit

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..api import newest
from ..errors import invalid, missing
from ..models import (
    ACTION_DEPLOYMENT_ATTEMPTS,
    ACTION_DEPLOYMENT_URL_CHARS,
    ActionDeployment,
    ActionDeploymentResolution,
    ActionDeploymentStatus,
    JobAttempt,
)

_LOOPBACK = ("127.0.0.1", "localhost")
_UNSAFE = re.compile(r"[\x00-\x20\x7f]")
END_STATES = {"succeeded": "success", "failed": "failure", "cancelled": "error"}
RECEIVER_STATES = {"accepted": "success", "rejected": "failure", "stopped": "error"}


def create(job, gate, now):
    """Record `job`'s deployment beside its new `gate` unless the job opted out."""
    if (job.plan or {}).get("deployment") is False:
        return None
    attempt = job.attempt
    return ActionDeployment.objects.create(
        repo_id=job.repo_id,
        job=job,
        gate=gate,
        environment_pk=gate.environment_pk,
        environment_name=gate.environment_name,
        environment_key=gate.environment_name.lower(),
        revision=gate.revision,
        digest=gate.digest,
        sha=attempt.run.source_commit,
        ref=str(((job.plan or {}).get("github") or {}).get("ref") or ""),
        actor_id=attempt.actor_id,
        created_at=now,
    )


def acceptable_url(raw):
    """`raw` if it is a URL the deployment may show, else None: at most 512 characters of HTTPS,
    or HTTP on a loopback host, with no whitespace or control characters.

    Every URL accepted here must also pass the SQL check in migration 0038, which compares the
    scheme and loopback host case-sensitively and allows only `:` or `/` after a loopback host;
    a URL the database refuses would otherwise fail the job's completion instead of being dropped.
    """
    if not isinstance(raw, str) or not raw or len(raw) > ACTION_DEPLOYMENT_URL_CHARS or _UNSAFE.search(raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if raw.startswith("https://") and parts.hostname:
        return raw
    if parts.scheme == "http" and parts.hostname in _LOOPBACK:
        prefix = f"http://{parts.hostname}"
        if raw == prefix or (raw.startswith(prefix) and raw[len(prefix)] in ":/"):
            return raw
    return None


def record_url(job, raw):
    """Store the URL the job reported, if acceptable. Call before the job's final status."""
    url = acceptable_url(raw)
    if url is None:
        return False
    return ActionDeployment.objects.filter(job=job, url="").update(url=url) == 1


def _started_at(deployment):
    return (
        JobAttempt.objects.filter(job_id=deployment.job_id, permit_consumed_at__isnull=False)
        .order_by("permit_consumed_at")
        .values_list("permit_consumed_at", flat=True)
        .first()
    )


def _successor(deployment, request):
    """Return the next deployment to take effect and when it replaced this one."""
    if request is not None and request.state != "accepted":
        return None
    activated = request.resolved_at if request is not None else deployment.job.finished_at
    return (
        ActionDeployment.objects.annotate(activated_at=Coalesce("request__resolved_at", "job__finished_at"))
        .filter(
            Q(request__isnull=True) | Q(request__state="accepted"),
            Q(activated_at__gt=activated) | Q(activated_at=activated, pk__gt=deployment.pk),
            repo_id=deployment.repo_id,
            environment_key=deployment.environment_key,
            job__status="succeeded",
        )
        .order_by("activated_at", "pk")
        .values_list("pk", "activated_at")
        .first()
    )


def _released_at(gate, job):
    """When the gate let the job go, or None if it never did before the job ended.

    The evidence survives invalidation, which changes only the gate's status: a gate that needed
    no review was approved when it opened, and a reviewed one carries its decision. A rejected,
    expired or still pending gate released nothing, and a release due after the job ended (a timer
    outlived by a cancellation) never happened.
    """
    if gate.status not in ("approved", "invalidated") or (gate.needs_review and gate.decided_at is None):
        return None
    released = max(gate.release_at, gate.decided_at) if gate.decided_at else gate.release_at
    return released if released <= (job.finished_at or timezone.now()) else None


def _request_of(deployment):
    try:
        return deployment.request
    except ObjectDoesNotExist:
        return None


def _resolution_of(request):
    try:
        return request.resolution
    except ActionDeploymentResolution.DoesNotExist:
        return None


def _settled(request):
    """The description of how `request` settled, or None while it is open."""
    if request.state == "stopped":
        again = " again" if request.attempt_count else ""
        return f"The receiver request was not sent{again}: {request.reason}."
    if request.state not in ("accepted", "rejected"):
        return None
    if _resolution_of(request) is not None:
        return f"An administrator recorded the deployment as {request.state} by the receiver."
    return f"The receiver {request.state} the deployment."


def history(deployment):
    """Every status of `deployment`, oldest first, as dicts with state, description, URL and time."""
    gate, job = deployment.gate, deployment.job
    out = []

    def add(state, at, description="", *, environment_url="", log_url="", source="server"):
        out.append(
            {
                "state": state,
                "description": description,
                "environment_url": environment_url,
                "log_url": log_url,
                "created_at": at,
                "source": source,
            }
        )

    waits = gate.needs_review or gate.release_at > gate.created_at
    add("waiting" if waits else "queued", gate.created_at)
    if waits and (released := _released_at(gate, job)):
        add("queued", released)
    if started := _started_at(deployment):
        add("in_progress", started)
    posted = ActionDeploymentStatus.objects.filter(
        repo_id=deployment.repo_id, deployment_id=deployment.pk, run_id=job.attempt.run_id
    )
    for row in posted.order_by("pk"):
        add(row.state, row.created_at, row.description, environment_url="", log_url=row.target_url, source="job")
    if job.status in END_STATES and job.finished_at is not None:
        add(END_STATES[job.status], job.finished_at, job.reason, environment_url=deployment.url)
    request = _request_of(deployment)
    if request is not None:
        add("pending", request.created_at, "Waiting for the receiver to confirm the deployment.", source="receiver")
        if (settled := _settled(request)) and request.resolved_at is not None:
            add(RECEIVER_STATES[request.state], request.resolved_at, settled, source="receiver")
    if job.status == "succeeded" and job.finished_at and (later := _successor(deployment, request)):
        successor_id, replaced_at = later
        add("inactive", replaced_at, f"Replaced by deployment {successor_id}.")
    order = {"server": 0, "job": 1, "receiver": 2}
    out.sort(key=lambda item: (item["created_at"], item["state"] == "inactive", order[item["source"]]))
    return out


def _attempt(row):
    return {
        "number": row.number,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "outcome": row.outcome,
        "http_status": row.http_status,
        "checks": row.checks,
        "checked_at": row.checked_at,
        "check_outcome": row.check_outcome or None,
        "check_status": row.check_status,
    }


def receiver_request(deployment):
    """The deployment's receiver request with its attempts and resolution, or None."""
    request = _request_of(deployment)
    if request is None:
        return None
    attempts = list(request.attempts.order_by("number"))
    resolution = _resolution_of(request)
    return {
        "receiver": request.destination,
        "state": request.state,
        "reason": request.reason,
        "attempt_count": request.attempt_count,
        "attempt_limit": ACTION_DEPLOYMENT_ATTEMPTS,
        "created_at": request.created_at,
        "resolved_at": request.resolved_at,
        "resolvable": request.state == "unresolved"
        and request.attempt_count == ACTION_DEPLOYMENT_ATTEMPTS
        and bool(attempts)
        and attempts[-1].outcome != "sending",
        "resolution": None
        if resolution is None
        else {
            "state": resolution.state,
            "comment": resolution.comment,
            "actor": resolution.actor.username,
            "created_at": resolution.created_at,
        },
        "attempts": [_attempt(row) for row in attempts],
    }


def _summary(deployment, state):
    job, gate = deployment.job, deployment.gate
    request = _request_of(deployment)
    return {
        "id": deployment.pk,
        "environment": deployment.environment_name,
        "revision": deployment.revision,
        "run_id": job.attempt.run_id,
        "attempt_number": job.attempt.attempt_number,
        "job_id": job.pk,
        "job": job.job_id,
        "matrix_key": job.matrix_key,
        "sha": deployment.sha,
        "ref": deployment.ref,
        "actor": deployment.actor.username,
        "reviewer": gate.decided_by.username if gate.decided_by_id else None,
        "decided_at": gate.decided_at,
        "url": deployment.url,
        "digest": deployment.digest,
        "created_at": deployment.created_at,
        "state": state,
        "receiver_state": None if request is None else request.state,
    }


def _rows(repo):
    return ActionDeployment.objects.filter(repo=repo).select_related(
        "job__attempt", "gate__decided_by", "actor", "request__resolution__actor"
    )


def listing(repo, before, environment=None):
    """A page of the repository's deployments, newest first, optionally for one environment."""
    rows = _rows(repo)
    if environment is not None:
        if not environment or len(environment) > 255:
            raise invalid("environment must be an environment name.")
        rows = rows.filter(environment_key=environment.lower())
    return newest(rows, before, lambda row: _summary(row, history(row)[-1]["state"]))


def detail(repo, deployment_id):
    """One deployment with its provenance and full status history."""
    row = _rows(repo).filter(pk=deployment_id).first()
    if row is None:
        raise missing()
    statuses = history(row)
    return {
        **_summary(row, statuses[-1]["state"]),
        "comment": row.gate.comment,
        "statuses": statuses,
        "request": receiver_request(row),
    }
