"""Bounded, resumable observation under the repository writer lock."""

import time

from django.db import transaction

from . import admission, merges, workflows
from .errors import Limit, Problem
from .models import Observation, Pull, Repository, Run, ScanCursor
from .publication import locked

BRANCH = -1
SCHEDULE = 0
MAX_PAIRS = 100


def pairs(repo, position):
    for flow in workflows.latest(repo).filter(pk__gte=position.workflow_id).order_by("pk"):
        if not workflows.enabled(flow):
            continue
        after = position.source if flow.pk == position.workflow_id else BRANCH - 1
        triggers = flow.definition["triggers"]
        if "branch" in triggers and after < BRANCH:
            yield flow, BRANCH, None
        if "schedule" in triggers and after < SCHEDULE:
            yield flow, SCHEDULE, None
        if "pull" in triggers:
            pulls = Pull.objects.filter(
                repo=repo,
                base=flow.definition["branch"],
                number__gt=max(after, 0),
                lifecycle__state="open",
            )
            for pull in pulls.select_related("lifecycle").order_by("number")[: MAX_PAIRS + 1]:
                yield flow, pull.number, pull


def observe(work, flow, source, pull):
    if pull:
        revision = work.comparison(pull)
        if not revision:
            return None, {}
        generation = pull.lifecycle.generation
        base, head = revision["base_oid"], revision["head_oid"]
        return f"{generation}:{base}:{head}", dict(
            trigger="pull", pull=pull, oid=head, generation=generation, base_oid=base
        )
    oid = work.ref("refs/heads/" + flow.definition["branch"])
    if source == SCHEDULE:
        slot = workflows.slot(flow.definition["interval"])
        return oid, dict(trigger="schedule", oid=oid, slot=slot)
    return oid, dict(trigger="branch", oid=oid)


def record(flow, source, pin, inputs):
    if source == SCHEDULE:
        if not pin or Run.objects.filter(workflow=flow, slot=inputs["slot"]).exists():
            return 0
    else:
        row = Observation.objects.filter(workflow=flow, source=source).first()
        if row and row.pin == pin:
            return 0
        if not pin:
            if row:
                row.pin = None
                row.save(update_fields=["pin"])
            return 0
    admission.admit(flow, **inputs)
    if source != SCHEDULE:
        Observation.objects.update_or_create(workflow=flow, source=source, defaults={"pin": pin})
    return 1


def scan(repo):
    deadline = time.monotonic() + 10
    examined = admitted = pending = 0
    with locked(repo) as work:
        work.deadline = deadline
        merges.ensure_resolved(work)
        position = ScanCursor.objects.filter(repo=repo).first() or ScanCursor(
            repo=repo, workflow_id=0, source=0
        )
        restart = None
        for flow, source, pull in pairs(repo, position):
            if examined >= MAX_PAIRS or time.monotonic() >= deadline:
                pending += 1
                break
            examined += 1
            snapshot = Repository.objects.get(pk=repo.pk)
            try:
                pin, inputs = observe(work, flow, source, pull)
            except Problem:
                # An unavailable comparison must not monopolize the first cursor position.
                pending += 1
            else:
                with transaction.atomic():
                    current = Repository.objects.select_related("owner").get(pk=repo.pk, ready=True)
                    admission.visibility(current, snapshot)
                    if current.owner.is_active and current.owner_id == flow.author_id:
                        try:
                            admitted += record(flow, source, pin, inputs)
                        except Limit:
                            # Resume at the first missed admission when capacity returns,
                            # while still recording absences for the rest of this pass.
                            if restart is None:
                                restart = (position.workflow_id, position.source)
                            pending += 1
                    else:
                        pending += 1
            position.workflow_id, position.source = flow.pk, source
        else:
            position.workflow_id = position.source = 0
        if restart:
            position.workflow_id, position.source = restart
        if examined or position.workflow_id or ScanCursor.objects.filter(repo=repo).exists():
            position.save()
    return examined, admitted, pending
