"""Append deliveries in the subject's write transaction. Only the worker reads targets."""

import json
from uuid import uuid4

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import F
from django.utils import timezone

from .models import Delivery, MergeAudience, RunAudience, Subscription

QUEUE_LIMIT = 1000


def capture(repo_id, event, subject_id, oid=None, *, audience=None):
    hooks = Subscription.objects.filter(
        repo_id=repo_id, removed=False, visibility_version=F("repo__visibility_version")
    )
    if audience is not None:
        hooks = hooks.filter(visibility_version__in=audience.values("version"))
    selected = [h for h in hooks.order_by("pk") if event in h.events]
    if not selected:
        return
    outstanding = Delivery.objects.filter(hook__repo_id=repo_id, status__in=("waiting", "sending"))
    room = max(0, QUEUE_LIMIT - outstanding.count())
    now = timezone.now()
    for hook in selected[:room]:
        payload = dict(
            delivery=uuid4(), event=event, occurred_at=now, subject_id=subject_id, oid=oid
        )
        body = json.dumps(
            dict(repo_id=repo_id, **payload),
            cls=DjangoJSONEncoder,
            sort_keys=True,
            separators=(",", ":"),
        )
        Delivery.objects.create(hook=hook, body=body, next_at=now, **payload)
    if len(selected) > room:
        Subscription.objects.filter(pk__in=[h.pk for h in selected[room:]]).update(
            missed=F("missed") + 1, last_missed_at=now
        )


def completed(run):
    capture(
        run.repo_id, "run.completed", run.pk, run.oid, audience=RunAudience.objects.filter(run=run)
    )


def merged(attempt):
    capture(
        attempt.pull.repo_id,
        "pull.merged",
        attempt.pk,
        attempt.candidate_oid,
        audience=MergeAudience.objects.filter(attempt=attempt),
    )
