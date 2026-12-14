"""Leaf helper for invalidating pending Actions admissions without import cycles."""

from ..models import ActionAttempt


def invalidate_pending(repo, *, path=None, exclude_policy_id=None, reason="authority_changed"):
    """Transition matching pending ActionAttempt rows to invalidated."""
    rows = ActionAttempt.objects.filter(repo=repo, status="pending")
    if path is not None:
        rows = rows.filter(run__path=path)
    if exclude_policy_id is not None:
        rows = rows.exclude(policy_id=exclude_policy_id)
    return rows.update(status="invalidated", reason=reason)
