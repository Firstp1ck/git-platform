"""Deployment records of jobs that name an environment.

A gated job records one deployment unless it sets `deployment: false`. The record copies the
gate's environment, revision and binding digest, the run's commit and ref and the attempt's actor;
only the URL the job reports is added later. The status history is derived from the gate, the job
and its claims, which are already immutable once written, plus statuses the job posts through the
compatibility API. Deriving it means every path that ends a job (results, cancellation, the
reconciler, decisions, invalidation) produces the right end state without its own hook.
"""

import re
from urllib.parse import urlsplit

from django.utils import timezone

from ..api import newest
from ..errors import invalid, missing
from ..models import (
    ACTION_DEPLOYMENT_URL_CHARS,
    ActionDeployment,
    ActionDeploymentStatus,
    JobAttempt,
)

_LOOPBACK = ("127.0.0.1", "localhost")
_UNSAFE = re.compile(r"[\x00-\x20\x7f]")
END_STATES = {"succeeded": "success", "failed": "failure", "cancelled": "error"}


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
    or HTTP on a loopback host, with no whitespace or control characters."""
    if not isinstance(raw, str) or not raw or len(raw) > ACTION_DEPLOYMENT_URL_CHARS or _UNSAFE.search(raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.hostname:
        return raw
    if parts.scheme == "http" and parts.hostname in _LOOPBACK and raw.startswith(f"http://{parts.hostname}"):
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


def _successor(deployment):
    """The first later deployment to the same environment name that succeeded, or None."""
    return (
        ActionDeployment.objects.filter(
            repo_id=deployment.repo_id,
            environment_key=deployment.environment_key,
            pk__gt=deployment.pk,
            job__status="succeeded",
        )
        .select_related("job")
        .order_by("pk")
        .first()
    )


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
    released = max(gate.release_at, gate.decided_at) if gate.decided_at else gate.release_at
    if waits and gate.status == "approved" and released <= timezone.now():
        add("queued", released)
    if started := _started_at(deployment):
        add("in_progress", started)
    for row in ActionDeploymentStatus.objects.filter(repo_id=deployment.repo_id, deployment_id=deployment.pk):
        add(row.state, row.created_at, row.description, environment_url="", log_url=row.target_url, source="job")
    if job.status in END_STATES and job.finished_at is not None:
        add(END_STATES[job.status], job.finished_at, job.reason, environment_url=deployment.url)
        if job.status == "succeeded" and (later := _successor(deployment)) and later.job.finished_at:
            add("inactive", later.job.finished_at, f"Replaced by deployment {later.pk}.")
    order = {"server": 0, "job": 1}
    out.sort(key=lambda item: (item["created_at"], order[item["source"]]))
    return out


def _summary(deployment, state):
    job, gate = deployment.job, deployment.gate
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
    }


def _rows(repo):
    return ActionDeployment.objects.filter(repo=repo).select_related(
        "job__attempt", "gate__decided_by", "actor"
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
    return {**_summary(row, statuses[-1]["state"]), "comment": row.gate.comment, "statuses": statuses}
