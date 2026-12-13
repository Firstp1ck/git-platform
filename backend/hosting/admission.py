"""Run admissions and source checks. Hold the repository writer lock across Git reads."""

import re
from datetime import timedelta

from django.utils import timezone

from . import events, landing, merges, workflows
from .access import reauthorize
from .collaboration import positive
from .errors import Limit, Problem, Unavailable, invalid, missing
from .models import FINISHED, UNFINISHED, PullLifecycle, Run
from .publication import OID
from .reviews import get_pull

QUEUE_LIMIT = 64
RETENTION = timedelta(days=30)


def visibility(repo, snapshot):
    if repo.visibility_version != snapshot.visibility_version:
        raise Unavailable("Repository visibility check")


def find(repo, pk):
    row = Run.objects.filter(repo=repo, pk=pk).select_related("workflow", "pull", "actor").first()
    if not row:
        raise missing()
    return row


def authority(flow, actor):
    if actor is None:
        return dict(actor=flow.author, authority="automatic")
    if actor.external:
        return dict(
            actor=actor.user,
            authority="dispatch",
            dispatch=actor.token,
            token_digest=actor.token.digest,
        )
    return dict(
        actor=actor.user,
        authority="token" if actor.token else "session",
        **merges.credential(actor),
    )


def authorize(run, repo):
    if run.authority == "automatic":
        return repo.owner_id == run.actor_id == run.workflow.author_id and repo.owner.is_active
    if run.authority == "dispatch":
        return (
            repo.owner_id == run.actor_id
            and repo.owner.is_active
            and repo.dispatchtoken_set.filter(
                pk=run.dispatch_id,
                workflow_id=run.workflow_id,
                user_id=run.actor_id,
                digest=run.token_digest,
                revoked=False,
            ).exists()
        )
    try:
        reauthorize(merges.original_actor(run), repo, "can_push")
    except Problem:
        return False
    return True


def check_source(work, flow, pull, oid, base_oid, generation):
    if not re.fullmatch(OID, oid) or (pull and not re.fullmatch(OID, base_oid)):
        raise invalid()
    branch = flow.definition["branch"]
    if pull:
        if pull.external:
            raise workflows.unavailable()
        # A claimed run can outlive an entire close/reopen cycle.
        lifecycle = PullLifecycle.objects.get(pull=pull)
        if pull.base != branch or lifecycle.state != "open":
            raise workflows.unavailable()
        if lifecycle.generation != generation:
            raise Problem(409, "revision_changed", "Refresh the comparison.")
        landing.comparison(work, pull, dict(base_oid=base_oid, head_oid=oid))
    else:
        tip = work.ref("refs/heads/" + branch)
        if not tip:
            raise Problem(404, "ref_not_found", "Branch not found.")
        if oid != tip:
            raise Problem(409, "revision_changed", "The selected source changed.")


def inputs(work, actor, data, workflow_id=None, number=None, retry=None):
    repo = work.repo
    if retry:
        previous = find(repo, retry)
        if previous.status not in FINISHED:
            raise workflows.unavailable()
        pull = previous.pull
        workflow_id = previous.workflow_id
        oid, base_oid, generation = previous.oid, previous.base_oid, previous.generation
    elif number:
        pull = get_pull(repo, number)
        workflow_id = positive(data["workflow_id"])
        oid, base_oid, generation = data["head_oid"], data["base_oid"], positive(data["generation"])
    else:
        pull = base_oid = generation = None
        oid = data["oid"]
    if pull and pull.external:
        raise workflows.unavailable()
    trigger = "pull" if pull else "external" if actor.external else "manual"
    flow = workflows.current(repo, workflow_id, trigger)
    check_source(work, flow, pull, oid, base_oid, generation)
    return dict(
        flow=flow,
        trigger=trigger,
        pull=pull,
        oid=oid,
        base_oid=base_oid,
        generation=generation,
        retry_of_id=retry,
    )


def admit(flow, trigger, oid, *, actor=None, pull=None, **pins):
    if pull and pull.external:
        raise workflows.unavailable()
    if Run.objects.filter(repo_id=flow.repo_id, status__in=UNFINISHED).count() >= QUEUE_LIMIT:
        raise Limit()
    steps = [
        dict(name=s["name"], status="waiting", duration_ms=None, exit_code=None)
        for s in flow.expanded
    ]
    return Run.objects.create(
        repo_id=flow.repo_id,
        workflow=flow,
        trigger=trigger,
        pull=pull,
        oid=oid,
        ref=pull.head if pull else flow.definition["branch"],
        steps=steps,
        **authority(flow, actor),
        **pins,
    )


def end_steps(steps, cancelled):
    for step in steps:
        if step["status"] == "waiting":
            step["status"] = "skipped"
        elif step["status"] == "running":
            step["status"] = "cancelled" if cancelled else "failed"


def cancel(run):
    if run.status in ("cancelled", "cancelling"):
        return
    if run.status == "waiting":
        run.status = run.reason = "cancelled"
        run.finished_at = timezone.now()
        end_steps(run.steps, True)
    elif run.status == "running":
        run.status = "cancelling"
    else:
        raise workflows.unavailable()
    run.cancel_requested = True
    run.save(update_fields=["status", "reason", "steps", "finished_at", "cancel_requested"])
    if run.status == "cancelled":
        events.completed(run)
