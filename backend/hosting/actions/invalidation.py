"""Leaf helper for invalidating pending/waiting Actions admissions without import cycles."""

from django.utils import timezone

from ..models import ActionAttempt, ActionJob


def invalidate_pending(repo, *, path=None, exclude_policy_id=None, reason="authority_changed"):
    """Transition matching pending or waiting ActionAttempt rows (and waiting jobs) to invalidated/cancelled."""
    rows = ActionAttempt.objects.filter(repo=repo, status__in=("pending", "waiting"))
    if path is not None:
        rows = rows.filter(run__path=path)
    if exclude_policy_id is not None:
        rows = rows.exclude(policy_id=exclude_policy_id)
    attempt_ids = list(rows.values_list("pk", flat=True))
    if not attempt_ids:
        return 0
    now = timezone.now()
    ActionJob.objects.filter(attempt_id__in=attempt_ids, status="waiting").update(
        status="cancelled",
        conclusion="cancelled",
        reason=reason,
        finished_at=now,
    )
    return ActionAttempt.objects.filter(pk__in=attempt_ids, status__in=("pending", "waiting")).update(
        status="invalidated", reason=reason
    )
