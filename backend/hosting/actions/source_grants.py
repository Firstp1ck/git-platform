"""Short-lived, stateless credentials for one accepted source agreement and job claim."""

import base64
import re
from datetime import UTC, datetime

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from ..access import auth_required, forbidden
from ..errors import Problem
from ..models import ActionAttemptGraph, ActionGrant
from . import grants, source_approvals

PREFIX = "gpsrc1_"
MAX_ID = 2**63 - 1
LIFETIME = 300


def _token(parent, approval_id, expires):
    claim = parent.claim
    prefix = f"{PREFIX}{parent.pk:016x}{expires:016x}"
    message = (
        f"{prefix}:{approval_id}:{parent.token_digest}:{claim.pk}:{claim.claim_id}:"
        f"{claim.generation}:{parent.job_id}:{parent.repo_id}"
    )
    mac = salted_hmac("hosting.actions.source_grants", message, algorithm="sha256")
    return prefix + mac.hexdigest()


def _credential(request):
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if len(header) > 1024:
        raise auth_required()
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(value, validate=True).decode()
        except ValueError:
            raise auth_required() from None
        _, _, value = decoded.partition(":")
    elif scheme.lower() != "bearer":
        raise auth_required()
    if not re.fullmatch(PREFIX + r"[0-9a-f]{96}", value):
        raise auth_required()
    return value


def _check_job(parent):
    claim, job = parent.claim, parent.job
    attempt = job.attempt
    run = attempt.run
    if not (
        parent.kind == "api_git"
        and grants.scope_allows(parent.scopes, "contents")
        and parent.repo_id == claim.repo_id == job.repo_id == attempt.repo_id == run.repo_id
        and claim.job_id == job.pk
        and claim.job_digest == job.job_digest
        and claim.generation == parent.generation
        and claim.pool_id == job.pool_id
        and claim.pool.trust_class == "standard"
        and claim.status == job.status == attempt.status == "running"
        and claim.permit_id
        and claim.permit_consumed_at
        and claim.job_deadline_at
        and not job.cancel_requested
        and ActionAttemptGraph.objects.filter(attempt=attempt, cancel_requested_at=None).exists()
        and job.plan.get("event_trust", "trusted") == "trusted"
        and not grants.untrusted_run(run)
    ):
        raise forbidden()


def _check_agreement(parent, agreement):
    if agreement is None:
        raise forbidden()
    job = parent.job
    attempt = job.attempt
    run = attempt.run
    policy = agreement.policy
    definition = policy.definition
    if not (
        parent.repo_id == agreement.consumer_repo_id == policy.repo_id == definition.repo_id
        and attempt.original_owner_id == agreement.consumer_owner_id
        and attempt.visibility_version == agreement.consumer_visibility_version
        and attempt.mode_version == agreement.consumer_mode_version
        and attempt.policy_id == policy.pk
        and attempt.policy_version == policy.version
        and run.path == policy.path == definition.path
        and run.definition_id == definition.pk
        and run.source_commit == definition.source_commit == job.plan.get("source_commit")
        and policy.approval_fingerprint == definition.approval_fingerprint
    ):
        raise forbidden()


def _authorized(operation, *args):
    # Live checks can invalidate attempts and revoke grants. Commit those changes on denial.
    with transaction.atomic():
        try:
            return operation(*args)
        except Problem as error:
            failure = error
    raise failure


def issue(request, source_repo, source_commit):
    return _authorized(_issue, request, source_repo, source_commit)


def _issue(request, source_repo, source_commit):
    parent = grants.authenticate_grant(request, required_scope="contents")
    _check_job(parent)
    agreement = source_approvals.matching_agreement(
        parent.repo_id, parent.job.attempt.policy_id, source_repo, source_commit
    )
    _check_agreement(parent, agreement)
    now = timezone.now().timestamp()
    expires = int(
        min(now + LIFETIME, parent.expires_at.timestamp(), parent.claim.job_deadline_at.timestamp())
    )
    if expires <= now:
        raise auth_required()
    return {
        "token": _token(parent, agreement.pk, expires),
        "approval_id": agreement.pk,
        "source_repo": agreement.source_repo_id,
        "source_commit": agreement.source_commit,
        "expires_at": datetime.fromtimestamp(expires, UTC).isoformat(),
    }


def authorize(request, approval_id):
    return _authorized(_authorize, request, approval_id, _credential(request))


def _authorize(request, approval_id, token):
    fields = token.removeprefix(PREFIX)
    parent_id, expires = int(fields[:16], 16), int(fields[16:32], 16)
    if not 0 < parent_id <= MAX_ID or expires <= timezone.now().timestamp():
        raise auth_required()
    parent = (
        ActionGrant.objects.select_related("claim").filter(pk=parent_id, kind="api_git").first()
    )
    if parent is None or not constant_time_compare(token, _token(parent, approval_id, expires)):
        raise auth_required()
    parent = grants.live_grant(parent_id)
    _check_job(parent)
    grants.count_api_request(request, parent)
    agreement = source_approvals.current_agreement(approval_id)
    _check_agreement(parent, agreement)
    return agreement
