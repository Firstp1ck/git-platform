"""Exclusive owner of GITHUB_TOKEN permission matrices and short-lived ActionGrant lifecycle (M4).

Strictly separates job credentials (`api_git`, `transfer`, `oidc`, `runtime`) from
native user sessions, native personal/package/dispatch tokens, and supervisor tokens.
"""

import base64
import hmac
import json
import secrets
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..access import auth_required, digest, forbidden
from ..errors import Problem, invalid
from ..models import ACTION_GRANT_KINDS, ActionEvent, ActionGrant
from . import admission

SUPPORTED_SCOPES = (
    "actions",
    "attestations",
    "checks",
    "contents",
    "deployments",
    "id-token",
    "issues",
    "models",
    "packages",
    "pages",
    "pull-requests",
    "repository-projects",
    "security-events",
    "statuses",
)

LEVEL_RANK = {"none": 0, "read": 1, "write": 2}
RANK_LEVEL = {0: "none", 1: "read", 2: "write"}

DEFAULT_JOB_PERMISSIONS = {s: ("read" if s == "contents" else "none") for s in SUPPORTED_SCOPES}

# Operator hard ceiling: jobs can NEVER write checks, manage repository policy, or mutate grants.
OPERATOR_MAX_CEILING = {
    "actions": "read",
    "attestations": "none",
    "checks": "none",
    "contents": "write",
    "deployments": "write",
    "id-token": "write",
    "issues": "write",
    "models": "none",
    "packages": "read",
    "pages": "none",
    "pull-requests": "write",
    "repository-projects": "none",
    "security-events": "read",
    "statuses": "read",
}

DEFAULT_REPO_POLICY_CEILING = {
    "actions": "read",
    "attestations": "none",
    "checks": "none",
    "contents": "read",
    "deployments": "read",
    "id-token": "none",
    "issues": "read",
    "models": "none",
    "packages": "read",
    "pages": "none",
    "pull-requests": "read",
    "repository-projects": "none",
    "security-events": "read",
    "statuses": "read",
}

# What an owner's approval can grant: the default ceiling plus `id-token: write`. That scope writes
# nothing to the repository; it lets the job mint identity tokens (item 40), and it is part of the
# approval fingerprint, so the owner approves it explicitly.
APPROVABLE_CEILING = {**DEFAULT_REPO_POLICY_CEILING, "id-token": "write"}

# `event_trust` of runs from approved fork pull request revisions (set by the server, never by input).
UNTRUSTED_FORK = "untrusted_fork"
UNTRUSTED_FORK_CEILING = {s: ("read" if s == "contents" else "none") for s in SUPPORTED_SCOPES}


def untrusted_run(run):
    """Whether `run` ran an approved fork revision. Only a `fork_approval:` event can start one, and
    SQL ties that origin to an approval, so a run's inputs or payload cannot claim or shed it."""
    key = run.event_key or ""
    if run.event_name != "pull_request" or not key.startswith("event:"):
        return False
    return ActionEvent.objects.filter(
        pk=int(key.removeprefix("event:")), repo_id=run.repo_id, origin_op__startswith="fork_approval:"
    ).exists()

# Compatibility API and scoped Git requests one api_git grant (one claim) may make.
API_RATE_LIMIT_PER_GRANT = 1000
# Identity tokens one oidc grant (one claim) may mint.
OIDC_TOKENS_PER_GRANT = 100

TRANSFER_GRANT_TTL_SECONDS = 300  # 5 minutes per M4 spec
MAX_API_GRANT_TTL_SECONDS = 7200


def parse_permissions_spec(spec, *, default_if_none=None):
    """Parse GitHub workflow/job `permissions` (`None`, `{}`, `read-all`, `write-all`, or map).

    In an explicit mapping (including `{}`), every unspecified scope becomes `"none"`.
    Unsupported scope names or values raise a `Problem(400, "actions_unsupported_permission")`.
    """
    if spec is None:
        return dict(default_if_none or DEFAULT_JOB_PERMISSIONS)
    if isinstance(spec, str):
        if spec == "read-all":
            return {s: "read" for s in SUPPORTED_SCOPES}
        if spec == "write-all":
            return {s: "write" for s in SUPPORTED_SCOPES}
        raise Problem(
            400,
            "actions_unsupported_permission",
            f"Unsupported permissions shorthand {spec!r}.",
        )
    if not isinstance(spec, dict):
        raise Problem(
            400,
            "actions_unsupported_permission",
            "Permissions must be 'read-all', 'write-all', or a mapping of scope to none/read/write.",
        )
    # Explicit map (including `{}`): all unspecified scopes become "none"
    resolved = {s: "none" for s in SUPPORTED_SCOPES}
    for scope, level in spec.items():
        if scope not in SUPPORTED_SCOPES:
            raise Problem(
                400,
                "actions_unsupported_permission",
                f"Unsupported permission scope {scope!r}.",
            )
        if level not in LEVEL_RANK:
            raise Problem(
                400,
                "actions_unsupported_permission",
                f"Unsupported permission level {level!r} for scope {scope!r}.",
            )
        resolved[scope] = level
    return resolved


def approval_ceiling(workflow_spec, job_specs):
    """Return the sparse permission ceiling an owner approves for one workflow revision.

    Unions every job's requested map (job overrides workflow, otherwise the default) and caps it at
    `APPROVABLE_CEILING`, so approving a workflow approves exactly the read scopes it asks for, and
    `id-token: write` when asked, but never a scope that writes to the repository. Only non-`none`
    scopes are kept, which leaves the fingerprint of a workflow without permissions unchanged (`{"contents": "read"}`).
    """
    requested = []
    for spec in job_specs or [None]:
        requested.append(parse_permissions_spec(spec if spec is not None else workflow_spec))
    union = {
        s: RANK_LEVEL[max(LEVEL_RANK[m.get(s, "none")] for m in requested)] for s in SUPPORTED_SCOPES
    }
    capped = intersect_permissions(union, APPROVABLE_CEILING)
    # `id-token: read` grants nothing (tokens need write), so it stays out of the fingerprint, as
    # it did before approval could grant write: `read-all` approvals keep their fingerprints.
    if capped["id-token"] != "write":
        capped["id-token"] = "none"
    return {s: level for s, level in sorted(capped.items()) if level != "none"}


def intersect_permissions(*maps):
    """Intersect multiple scope maps by taking the minimum level per scope."""
    result = {s: "write" for s in SUPPORTED_SCOPES}
    for m in maps:
        if m is None:
            continue
        for s in SUPPORTED_SCOPES:
            cur = LEVEL_RANK[result[s]]
            cap = LEVEL_RANK.get(m.get(s, "none"), 0)
            result[s] = RANK_LEVEL[min(cur, cap)]
    return result


def compute_effective_permissions(
    workflow_spec=None,
    job_spec=None,
    *,
    operator_ceiling=None,
    repo_policy_ceiling=None,
    event_trust="trusted",
    actor_can_push=True,
    caller_ceiling=None,
    env_ceiling=None,
):
    """Compute effective GITHUB_TOKEN permissions applying GitHub overrides and all ceilings.

    Job-level `permissions` replaces workflow-level `permissions` (when specified),
    then the requested map is intersected with operator, repo policy, event trust,
    original principal, reusable caller, and environment ceilings.
    """
    if job_spec is not None:
        requested = parse_permissions_spec(job_spec)
    elif workflow_spec is not None:
        requested = parse_permissions_spec(workflow_spec)
    else:
        requested = dict(DEFAULT_JOB_PERMISSIONS)

    op_cap = parse_permissions_spec(operator_ceiling) if isinstance(operator_ceiling, (dict, str)) else dict(OPERATOR_MAX_CEILING)
    # Hard invariant: jobs can NEVER receive checks: write regardless of overrides
    op_cap["checks"] = "none"

    repo_cap = (
        parse_permissions_spec(repo_policy_ceiling)
        if isinstance(repo_policy_ceiling, (dict, str))
        else dict(DEFAULT_REPO_POLICY_CEILING)
    )
    trust_cap = UNTRUSTED_FORK_CEILING if event_trust != "trusted" else None
    actor_cap = (
        None
        if actor_can_push
        else {s: ("read" if LEVEL_RANK[op_cap[s]] >= 1 else "none") for s in SUPPORTED_SCOPES}
    )
    caller_cap = parse_permissions_spec(caller_ceiling) if caller_ceiling is not None else None
    env_cap = parse_permissions_spec(env_ceiling) if env_ceiling is not None else None

    return intersect_permissions(
        requested,
        op_cap,
        repo_cap,
        trust_cap,
        actor_cap,
        caller_cap,
        env_cap,
    )


TRANSFER_SCOPES = ("artifacts", "cache", "bundles")


def scope_allows(scopes, scope_name, required_level="read"):
    if scope_name not in SUPPORTED_SCOPES and scope_name not in TRANSFER_SCOPES:
        return False
    have = LEVEL_RANK.get((scopes or {}).get(scope_name, "none"), 0)
    need = LEVEL_RANK.get(required_level, 2)
    return have >= need


def _runtime_token(claim, expires_at):
    """A JWT-shaped runtime token. The artifact actions decode it without verification to read
    their run and job IDs from `scp`; the server authenticates it only by digest, so the random
    third segment carries the secret and the payload is never trusted."""

    def segment(value):
        raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    payload = {
        "scp": f"Actions.Results:{claim.job.attempt.run_id}:{claim.job_id}",
        "exp": int(expires_at.timestamp()),
    }
    return f"{segment({'alg': 'HS256', 'typ': 'JWT'})}.{segment(payload)}.{secrets.token_urlsafe(32)}"


def _create_grant(claim, *, kind, scopes, ttl_seconds, audience="local-compat"):
    if kind not in ACTION_GRANT_KINDS:
        raise invalid(f"Unsupported grant kind {kind!r}.")
    now = timezone.now()
    attempt = claim.job.attempt
    authority_version = (
        (attempt.policy_version or 1) * 100000
        + attempt.visibility_version * 100
        + attempt.mode_version
    )
    limits = (claim.job.plan or {}).get("limits") or {}
    job_max_ttl = int(limits.get("job_timeout_seconds") or claim.pool.job_timeout_seconds)
    effective_ttl = max(1, min(int(ttl_seconds), job_max_ttl, MAX_API_GRANT_TTL_SECONDS))
    expires_at = now + timedelta(seconds=effective_ttl)
    if claim.job_deadline_at is not None and expires_at > claim.job_deadline_at:
        expires_at = max(now + timedelta(seconds=1), claim.job_deadline_at)

    raw_token = _runtime_token(claim, expires_at) if kind == "runtime" else f"gpact_{kind}_{secrets.token_urlsafe(32)}"
    grant = ActionGrant.objects.create(
        repo=claim.repo,
        job=claim.job,
        claim=claim,
        kind=kind,
        token_digest=digest(raw_token),
        scopes=dict(scopes),
        audience=audience,
        authority_version=authority_version,
        generation=claim.generation,
        expires_at=expires_at,
    )
    return grant, raw_token


def issue_claim_grants(claim, *, scopes=None, audience="local-compat"):
    """Revoke prior-generation grants for this job and issue fresh distinct api_git, transfer and runtime grants."""
    now = timezone.now()
    effective_scopes = dict(scopes) if scopes is not None else dict(DEFAULT_JOB_PERMISSIONS)
    with transaction.atomic():
        # Rotate per claim: revoke any earlier-generation active grants for this job
        ActionGrant.objects.filter(job=claim.job, revoked_at__isnull=True).update(
            revoked_at=now, revoke_reason="rotated_new_claim"
        )
        limits = (claim.job.plan or {}).get("limits") or {}
        api_ttl = int(limits.get("job_timeout_seconds") or claim.pool.job_timeout_seconds)
        api_grant, api_token = _create_grant(
            claim,
            kind="api_git",
            scopes=effective_scopes,
            ttl_seconds=api_ttl,
            audience=audience,
        )
        transfer_grant, transfer_token = _create_grant(
            claim,
            kind="transfer",
            scopes={"artifacts": "write", "cache": "write", "bundles": "read"},
            ttl_seconds=TRANSFER_GRANT_TTL_SECONDS,
            audience=f"{audience}:transfer",
        )
        # Step code keeps ACTIONS_RUNTIME_TOKEN for the whole job, so it lives as long as the API grant.
        runtime_grant, runtime_token = _create_grant(
            claim,
            kind="runtime",
            scopes={"artifacts": "write", "cache": "write"},
            ttl_seconds=api_ttl,
            audience=f"{audience}:runtime",
        )
        # Only a job whose effective permissions grant id-token: write may request identity
        # tokens; fork runs never do, because their ceiling is none.
        oidc_grant, oidc_token = None, None
        if effective_scopes.get("id-token") == "write":
            oidc_grant, oidc_token = _create_grant(
                claim,
                kind="oidc",
                scopes={"id-token": "write"},
                ttl_seconds=api_ttl,
                audience=f"{audience}:oidc",
            )
    return {
        "api_grant": api_grant,
        "api_token": api_token,
        "transfer_grant": transfer_grant,
        "transfer_token": transfer_token,
        "runtime_grant": runtime_grant,
        "runtime_token": runtime_token,
        "oidc_grant": oidc_grant,
        "oidc_token": oidc_token,
    }


def revoke_claim_grants(claim, reason="claim_finished"):
    """Immediately revoke all unrevoked grants bound to a claim."""
    return ActionGrant.objects.filter(claim=claim, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoke_reason=reason[:64]
    )


def revoke_job_grants(job, reason="job_finished"):
    """Immediately revoke all unrevoked grants bound to a job."""
    return ActionGrant.objects.filter(job=job, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoke_reason=reason[:64]
    )


def _extract_token(request):
    auth = request.META.get("HTTP_AUTHORIZATION", "").strip()
    if not auth or " " not in auth:
        return ""
    scheme, _, value = auth.partition(" ")
    scheme_low = scheme.lower()
    value = value.strip()
    if scheme_low in ("bearer", "token"):
        return value
    if scheme_low == "basic":
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
        if ":" in decoded:
            _user, _, pw = decoded.partition(":")
            return pw.strip()
    return ""


def runtime_kind(request):
    """`runtime` for a JWT-shaped bearer token, else `transfer`: runtime endpoints accept the job's
    ACTIONS_RUNTIME_TOKEN, which older workers set to the transfer token."""
    raw = _extract_token(request) or ""
    return "runtime" if raw.startswith("eyJ") else "transfer"


def _require_live(grant, *, allow_expired=False):
    """Raise 401 unless `grant` is unrevoked, unexpired and its claim, job, pool and attempt are
    still active and authorized; revokes the claim's grants when they are not."""
    if grant.revoked_at is not None:
        raise auth_required()
    now = timezone.now()
    if not allow_expired and grant.expires_at <= now:
        raise auth_required()

    claim = grant.claim
    job = grant.job
    if claim.status not in ("leased", "running", "cleaning") or job.cancel_requested:
        revoke_claim_grants(claim, "claim_inactive_or_cancelled")
        raise auth_required()
    if claim.lease_expires_at <= now:
        revoke_claim_grants(claim, "lease_expired")
        raise auth_required()
    if claim.job_deadline_at is not None and now >= claim.job_deadline_at:
        revoke_claim_grants(claim, "job_deadline_expired")
        raise auth_required()
    if not claim.pool.enabled:
        revoke_claim_grants(claim, "pool_disabled")
        raise auth_required()
    if not admission.revalidate_attempt(job.attempt, allow_active=True):
        revoke_claim_grants(claim, job.attempt.reason or "authority_revoked")
        raise auth_required()


def live_grant(grant_id):
    """The grant with primary key `grant_id`, freshly read, after the same live checks as an
    authenticated request. For signed transfer URLs, which carry a grant ID instead of its token.
    Raises 401 when the grant is missing or no longer live."""
    grant = (
        ActionGrant.objects.select_related("repo", "job", "job__attempt", "claim", "claim__pool")
        .filter(pk=grant_id)
        .first()
    )
    if grant is None:
        raise auth_required()
    _require_live(grant)
    return grant


def authenticate_grant(
    request,
    *,
    kind="api_git",
    repo=None,
    required_scope=None,
    required_level="read",
    allow_expired_for_renewal=False,
):
    """Authenticate an ActionGrant on compatibility routes with live claim, expiry, and authority checks."""
    raw = _extract_token(request)
    if not raw or not raw.startswith("eyJ" if kind == "runtime" else "gpact_") or not 32 <= len(raw) <= 512:
        raise auth_required()
    hashed = digest(raw)
    grant = (
        ActionGrant.objects.select_related("repo", "job", "job__attempt", "claim", "claim__pool")
        .filter(token_digest=hashed)
        .first()
    )
    if grant is None or not hmac.compare_digest(grant.token_digest, hashed):
        raise auth_required()
    if grant.kind != kind:
        raise forbidden()
    _require_live(grant, allow_expired=allow_expired_for_renewal)

    if repo is not None and grant.repo_id != repo.pk:
        raise Problem(
            403,
            "actions_cross_repo_forbidden",
            "Job grant is scoped strictly to its originating repository.",
        )

    if required_scope is not None:
        if not scope_allows(grant.scopes, required_scope, required_level):
            raise Problem(
                403,
                "actions_insufficient_scope",
                f"Job grant lacks {required_scope}:{required_level} permission.",
            )

    if kind == "api_git":
        count_api_request(request, grant)
    return grant


def count_api_request(request, grant):
    if not getattr(request, "_gp_rate_counted", False):
        # Count each HTTP request once, even when a handler re-authenticates after I/O.
        request._gp_rate_counted = True
        counted = ActionGrant.objects.filter(
            pk=grant.pk, request_count__lt=API_RATE_LIMIT_PER_GRANT
        ).update(request_count=F("request_count") + 1)
        if not counted:
            request.gp_rate_remaining = 0
            raise Problem(403, "actions_rate_limited", "API rate limit exceeded for this job.")
        grant.refresh_from_db(fields=["request_count"])
        request.gp_rate_remaining = max(0, API_RATE_LIMIT_PER_GRANT - grant.request_count)


def renew_transfer_grant(request):
    """Issue a fresh 5-minute transfer grant ONLY after fresh active claim & authority verification."""
    # Allow an active (or recently expired within grace) transfer grant to be renewed ONLY if
    # claim, lease, cancellation, and authority all pass live checks!
    old = authenticate_grant(request, kind="transfer", allow_expired_for_renewal=True)
    now = timezone.now()
    # Refuse renewal if expired more than 60s ago (stale replay protection)
    if old.expires_at + timedelta(seconds=60) < now:
        raise auth_required()
    with transaction.atomic():
        ActionGrant.objects.filter(pk=old.pk, revoked_at__isnull=True).update(
            revoked_at=now, revoke_reason="renewed"
        )
        fresh, raw = _create_grant(
            old.claim,
            kind="transfer",
            scopes=old.scopes,
            ttl_seconds=TRANSFER_GRANT_TTL_SECONDS,
            audience=old.audience,
        )
    return {
        "grant_id": fresh.pk,
        "token": raw,
        "expires_at": fresh.expires_at.isoformat(),
        "ttl_seconds": TRANSFER_GRANT_TTL_SECONDS,
    }
