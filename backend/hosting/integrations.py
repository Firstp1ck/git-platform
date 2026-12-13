"""Owner-confirmed subscriptions and inspection. Requests never transmit events."""

import re
from datetime import timedelta

from django.utils import timezone

from . import destinations, workflows
from .api import endpoint, fields, newest
from .collaboration import optional_fields, positive, record, submission
from .errors import Limit, Problem, invalid, missing
from .membership import log
from .models import DELIVERY_STATES, EVENTS, Delivery, Repository, Subscription

WINDOW = timedelta(hours=24)


def audience(repo):
    return dict(visibility=repo.visibility, visibility_version=repo.visibility_version)


def check_audience(repo, visibility, visibility_version):
    version = workflows.version(visibility_version)
    if visibility not in Repository.Visibility.values:
        raise invalid()
    if visibility != repo.visibility or version != repo.visibility_version:
        raise Problem(409, "visibility_changed", "Confirm the current repository audience.")


def changed():
    return Problem(409, "destination_changed", "Check the current destination.")


def authorized_hook(repo, hook):
    return (
        not hook.removed
        and repo.ready
        and repo.owner_id == hook.owner_id
        and repo.owner.is_active
        and repo.visibility_version == hook.visibility_version
        and repo.visibility == hook.visibility
    )


def subscribe(repo, user, name, generation, origin, revision, events, **confirmation):
    selected = events.split(",")
    generation = positive(generation)
    if (
        not re.fullmatch(workflows.NAME, name)
        or generation > 2147483647
        or not re.fullmatch("[0-9a-f]{64}", revision)
        or not set(selected) <= set(EVENTS)
        or len(selected) != len(set(selected))
    ):
        raise invalid()
    check_audience(repo, **confirmation)
    _, targets = destinations.configuration()
    target = targets.get(name)
    if not target or target.approval != dict(
        name=name, generation=generation, origin=origin, revision=revision
    ):
        raise changed()
    if not set(selected).issubset(target.allowed_events):
        raise invalid(
            "Select only events allowed by this destination: " + ", ".join(target.allowed_events)
        )
    hooks = repo.subscription_set.filter(removed=False)
    if hooks.filter(name=name).exists():
        raise Problem(
            409, "subscription_exists", "Remove the current subscription before replacing it."
        )
    if hooks.count() >= destinations.MAX_TARGETS:
        raise Limit()
    hook = Subscription.objects.create(
        repo=repo, owner=user, events=sorted(selected), **target.approval, **audience(repo)
    )
    log(repo, user, "Add subscription", str(hook.pk))
    return {"id": hook.pk}


@endpoint("GET", "POST", admin=True, atomic_read=True, atomic_post=True)
def hooks(request, repo):
    if request.method == "POST":
        receipt, data = submission(
            request,
            "name",
            "generation",
            "origin",
            "revision",
            "events",
            "visibility",
            "visibility_version",
        )
        return record(receipt, subscribe, repo, request.user, **data)
    fields(request)
    state, targets = destinations.configuration()
    items = []
    for hook in repo.subscription_set.filter(removed=False).order_by("pk"):
        target = targets.get(hook.name)
        items.append(
            dict(
                id=hook.pk,
                name=hook.name,
                generation=hook.generation,
                origin=hook.origin,
                events=hook.events,
                visibility=hook.visibility,
                missed=hook.missed,
                last_missed_at=hook.last_missed_at,
                active=authorized_hook(repo, hook) and target is not None and target.matches(hook),
            )
        )
    return dict(
        configuration=state,
        destinations=[targets[key].approval for key in sorted(targets)],
        items=items,
        **audience(repo),
    )


@endpoint("GET", admin=True, atomic_read=True)
def extensions(request, repo):
    fields(request)
    state, targets = destinations.configuration()
    subscriptions = repo.subscription_set.filter(removed=False).order_by("pk")
    return dict(
        configuration=state,
        destinations=[targets[key].metadata for key in sorted(targets)],
        subscriptions=list(subscriptions.values("id", "name", "revision")),
    )


def retire(repo, user, hook):
    if not hook.removed:
        hook.removed = True
        hook.save(update_fields=["removed"])
        log(repo, user, "Remove subscription", str(hook.pk))
    return {"ok": True}


@endpoint("POST", admin=True, atomic_post=True)
def remove(request, repo, hook_id):
    receipt, _ = submission(request)
    hook = Subscription.objects.filter(repo=repo, pk=hook_id).first()
    if not hook:
        raise missing()
    return record(receipt, retire, repo, request.user, hook)


def attempt_data(row):
    return dict(
        number=row.number,
        started_at=row.started_at,
        finished_at=row.finished_at,
        outcome=row.outcome,
        http_status=row.http_status,
        uncertain=row.outcome in ("timeout", "interrupted", "transport"),
    )


def summary(row, *, detail=False):
    attempts = [attempt_data(a) for a in sorted(row.attempts.all(), key=lambda a: a.number)]
    data = dict(
        id=row.pk,
        hook=row.hook_id,
        name=row.hook.name,
        delivery=row.delivery,
        event=row.event,
        occurred_at=row.occurred_at,
        subject_id=row.subject_id,
        oid=row.oid,
        status=row.status,
        attempt_count=row.attempt_count,
        last=attempts[-1] if attempts else None,
        next_at=row.next_at,
    )
    if detail:
        data["attempts"] = attempts
    return data


def find(repo, pk):
    row = Delivery.objects.select_related("hook").filter(hook__repo=repo, pk=pk).first()
    if not row:
        raise missing()
    return row


@endpoint("GET", admin=True, atomic_read=True)
def deliveries(request, repo, delivery_id=None):
    if delivery_id:
        fields(request)
        return summary(find(repo, delivery_id), detail=True)
    data = optional_fields(request, optional=("before", "status", "hook"))
    rows = (
        Delivery.objects.filter(hook__repo=repo).select_related("hook").prefetch_related("attempts")
    )
    if "hook" in data:
        rows = rows.filter(hook_id=positive(data["hook"]))
    if "status" in data:
        if data["status"] not in DELIVERY_STATES:
            raise invalid()
        rows = rows.filter(status=data["status"])
    return newest(rows, positive(data["before"]) if "before" in data else None, summary)


def advance(repo, user, pk, attempt):
    row = find(repo, pk)
    now = timezone.now()
    if (
        workflows.version(attempt) != row.attempt_count
        or row.attempt_count == 0
        or row.status != "waiting"
        or now >= row.occurred_at + WINDOW
        or not authorized_hook(repo, row.hook)
    ):
        raise Problem(409, "delivery_unavailable", "Refresh the delivery before retrying.")
    _, targets = destinations.configuration()
    target = targets.get(row.hook.name)
    if not target or not target.matches(row.hook, row.event):
        raise changed()
    if row.next_at > now:
        row.next_at = now
        row.save(update_fields=["next_at"])
        log(repo, user, "Retry delivery", str(row.pk))
    return {"ok": True}


@endpoint("POST", admin=True, atomic_post=True)
def retry(request, repo, delivery_id):
    receipt, data = submission(request, "attempt")
    return record(receipt, advance, repo, request.user, delivery_id, data["attempt"])
