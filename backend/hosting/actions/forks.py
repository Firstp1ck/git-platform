"""Member approvals that let one published fork revision run Actions as an untrusted run.

A fork pull request's own events never run. A member who may push, other than the pull request's
author, reviews the current revision and approves it; the approval captures one `pull_request`
event that runs that revision on isolated pools with a read-only token, no variables, no
environments and no release promotion. A new revision needs a new approval.
"""

from .. import proposal_store
from ..access import forbidden
from ..errors import Problem, missing
from ..membership import log
from ..models import ActionEvent, ActionForkApproval, Pull
from . import events


def _pull(repo, number):
    pull = Pull.objects.select_related("lifecycle", "author").filter(repo=repo, number=number).first()
    if pull is None:
        raise missing()
    return pull


def _serialize(row):
    return {
        "id": row.pk,
        "generation": row.revision.generation,
        "head_oid": row.revision.head_oid,
        "approver": row.approver.username,
        "created_at": row.created_at,
    }


def listing(repo, number):
    """Approvals of the pull request's revisions, newest first."""
    pull = _pull(repo, number)
    rows = ActionForkApproval.objects.filter(pull=pull).select_related("revision", "approver").order_by("-pk")
    return {"items": [_serialize(row) for row in rows]}


def approve(repo, user, number, generation, head_oid):
    """Approve the pull request's current fork revision and capture the event that runs it.

    Raises 404 for an unknown pull request, 403 for its author, 409 `not_a_fork` for a branch
    pull request, `pull_closed`, or `revision_changed` when `generation` and `head_oid` are not the
    current revision, and 503 while that revision is still being published.
    """
    pull = _pull(repo, number)
    if not pull.external:
        raise Problem(409, "not_a_fork", "Only fork pull requests need an approval to run Actions.")
    if pull.lifecycle.state != "open":
        raise Problem(409, "pull_closed", "Reopen the pull request before approving its revision.")
    if pull.author_id == user.pk:
        raise forbidden()
    revision = proposal_store.current(pull)
    if (revision.generation, revision.head_oid) != (generation, head_oid):
        raise Problem(409, "revision_changed", "The fork published another revision. Review it before approving.")
    row = ActionForkApproval.objects.create(repo=repo, pull=pull, revision=revision, approver=user)
    action = (
        ActionEvent.objects.filter(repo=repo, origin_op=f"proposal:{pull.pk}:{revision.generation}")
        .values_list("action", flat=True)
        .first()
    )
    events.capture_sql_event(
        repo,
        "pull_request",
        action or "synchronize",
        f"fork_approval:{row.pk}",
        actor=user,
        ref=f"refs/heads/{pull.base}",
        pull_number=pull.number,
        pull_generation=pull.lifecycle.generation,
        base_oid=revision.base_oid,
        head_oid=revision.head_oid,
        payload={
            "number": pull.number,
            "generation": revision.generation,
            "proposal_ref": revision.ref,
            "external": True,
            "author": pull.author.username,
            "approval_id": row.pk,
        },
        force_capture=True,
    )
    log(repo, user, "Approve fork revision for Actions", f"Pull {pull.number} generation {revision.generation}")
    return _serialize(row)
