"""OpenID Connect identity for Actions jobs: issuer, signing keys, discovery and JWKS.

The issuer is `{GIT_PLATFORM_HTTPS_ORIGIN}/_actions/oidc`, so issuance needs an HTTPS origin and
never names GitHub. Tokens are RS256 JWTs signed with the active key of the operator's key file
(`GIT_PLATFORM_ACTIONS_OIDC_KEYS`), JSON `{"active": kid, "keys": {kid: PKCS#8 PEM}}` with
3072- or 4096-bit RSA keys. JWKS publishes every key in the file, so a key added before it is
activated, or kept after it is replaced, verifies tokens during a rotation.
"""

import base64
import hashlib
import json
import uuid
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from django.db.models import F
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from ..errors import Problem
from ..membership import log
from ..models import ActionEvent, ActionGrant
from . import grants, keyfile

ISSUER_PATH = "/_actions/oidc"
MAX_KEYS = 4
KEY_SIZES = (3072, 4096)
NEW_KEY_SIZE = 3072
ALGORITHM = "RS256"
TOKEN_SECONDS = 300
CLAIMS_SUPPORTED = (
    "iss", "aud", "sub", "jti", "iat", "nbf", "exp",
    "repository", "repository_id", "repository_owner", "repository_owner_id",
    "ref", "ref_type", "sha", "workflow", "workflow_ref", "job_workflow_ref",
    "run_id", "run_number", "run_attempt", "actor", "actor_id", "event_name",
    "environment", "runner_environment",
    # Installation-specific: the job row's ID and the workflow job identifier, so a verifier can
    # tell apart jobs that share a workflow, ref, environment and attempt.
    "job_id", "job",
)


@dataclass(frozen=True)
class SigningKeys:
    active: str
    keys: dict  # kid -> RSAPrivateKey


def key_file_problem(detail):
    return Problem(503, "actions_oidc_key_file", detail)


def issuer():
    """The issuer URL; 503 when the installation has no HTTPS origin."""
    if not settings.HTTPS_ORIGIN:
        raise Problem(
            503,
            "actions_oidc_unconfigured",
            "Job identity tokens need an HTTPS origin; the operator sets GIT_PLATFORM_HTTPS_ORIGIN.",
        )
    return settings.HTTPS_ORIGIN + ISSUER_PATH


def parse_key(pem):
    """An RSA private key of an accepted size from PKCS#8 PEM text, or ValueError."""
    if not pem.startswith("-----BEGIN PRIVATE KEY-----"):
        raise ValueError("not PKCS#8 PEM")
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size not in KEY_SIZES:
        raise ValueError("not an accepted RSA key")
    return key


def load_keys():
    """Read and check the operator's OIDC key file; 503 when absent, unsafe or malformed."""
    configured = settings.ACTIONS_OIDC_KEYS
    if not configured:
        raise Problem(
            503,
            "actions_oidc_unconfigured",
            "Job identity tokens need a key file; the operator sets GIT_PLATFORM_ACTIONS_OIDC_KEYS.",
        )
    return load_ring(configured, "OIDC key file", key_file_problem)


def load_ring(configured, label, problem):
    """SigningKeys from the key file at `configured`; `problem(detail)` builds each refusal.

    Shared by job identity tokens and deployment proofs (`deployment_proof`), which keep separate
    files with the same form."""
    active, entries = keyfile.read(configured, label, problem, max_keys=MAX_KEYS, value_form="PEM strings")
    keys = {}
    for kid, pem in entries.items():
        try:
            keys[kid] = parse_key(pem)
        except (ValueError, TypeError):
            raise problem(
                f"Each key is an unencrypted PKCS#8 PEM RSA key of {' or '.join(map(str, KEY_SIZES))} bits."
            ) from None
    return SigningKeys(active, keys)


def new_key_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=NEW_KEY_SIZE)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _uint(value):
    return _b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def public_jwk(kid, key):
    numbers = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": ALGORITHM, "n": _uint(numbers.n), "e": _uint(numbers.e)}


def thumbprint(key):
    """RFC 7638 SHA-256 thumbprint, for operators comparing a published key with the file."""
    jwk = public_jwk("", key)
    canonical = json.dumps({"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}, separators=(",", ":"), sort_keys=True)
    return _b64url(hashlib.sha256(canonical.encode()).digest())


def jwks(keys):
    return {"keys": [public_jwk(kid, keys.keys[kid]) for kid in sorted(keys.keys)]}


def discovery():
    """The discovery document, served only while JWKS can be: issuer and usable keys."""
    iss = issuer()
    load_keys()
    return {
        "issuer": iss,
        "jwks_uri": f"{iss}/jwks",
        "subject_types_supported": ["public"],
        "response_types_supported": ["id_token"],
        "id_token_signing_alg_values_supported": [ALGORITHM],
        "scopes_supported": ["openid"],
        "claims_supported": list(CLAIMS_SUPPORTED),
    }


def sign(keys, claims, typ="JWT"):
    """A compact RS256 JWT of `claims` under the active key, with header type `typ`."""
    header = {"alg": ALGORITHM, "kid": keys.active, "typ": typ}
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":"), sort_keys=True).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    )
    signature = keys.keys[keys.active].sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return signing_input + "." + _b64url(signature)


def published_keys():
    """JWKS of the key file, served only while the installation can name its issuer."""
    issuer()
    return jwks(load_keys())


def _public(build):
    """A GET-only public JSON view; a configuration fault answers with its Problem."""

    @require_GET
    def view(request):
        try:
            return JsonResponse(build())
        except Problem as problem:
            return problem.response()

    return view


discovery_view = _public(discovery)
jwks_view = _public(published_keys)


def default_audience(repo):
    """GitHub's default audience names the repository owner; this names it on this installation."""
    return f"{settings.HTTPS_ORIGIN}/{repo.owner.username}"


def _audience(request, repo):
    requested = request.GET.get("audience")
    default = default_audience(repo)
    if requested is None or requested == "" or requested == default:
        return default
    # The operator's allow-list is the only rule: any audience on it was chosen deliberately.
    if requested not in settings.ACTIONS_OIDC_AUDIENCES:
        raise Problem(
            403,
            "actions_oidc_audience",
            "The audience is neither the default nor one the operator allows.",
        )
    return requested


def _ref_type(ref):
    # GitHub classifies a pull request's merge ref as a branch.
    if ref.startswith(("refs/heads/", "refs/pull/")):
        return "branch"
    if ref.startswith("refs/tags/"):
        return "tag"
    return ""


def subject(repository, event_name, ref, environment):
    """GitHub's subject format: the environment when the job has one, else the event or ref."""
    if environment:
        return f"repo:{repository}:environment:{environment}"
    if event_name in ("pull_request", "pull_request_target"):
        return f"repo:{repository}:pull_request"
    return f"repo:{repository}:ref:{ref}"


def job_claims(job, audience, now):
    """The identity claims of one job attempt; values come from stored rows, never the request."""
    from .graph import github_context

    attempt = job.attempt
    run = attempt.run
    repo = run.repo
    plan = job.plan or {}
    ctx = github_context(run=run, attempt=attempt, plan=plan, repo=repo)
    repository = ctx["repository"]
    # A pull request run tested its merge ref; `event_ref` is the target branch it was filtered by.
    ref = plan.get("merge_ref") or ctx["ref"]
    environment = plan.get("environment") or ""
    actor = triggering_actor(run)
    claims = {
        "iss": issuer(),
        "aud": audience,
        "sub": subject(repository, ctx["event_name"], ref, environment),
        "jti": str(uuid.uuid4()),
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(now.timestamp()) + TOKEN_SECONDS,
        "repository": repository,
        "repository_id": str(repo.pk),
        "repository_owner": repo.owner.username,
        "repository_owner_id": str(repo.owner_id),
        "ref": ref,
        "ref_type": _ref_type(ref),
        "sha": ctx["sha"],
        "workflow": ctx["workflow"],
        "workflow_ref": f"{repository}/{run.path}@{ref}",
        "job_workflow_ref": f"{repository}/{plan.get('workflow_file') or run.path}@{ref}",
        "run_id": ctx["run_id"],
        "run_number": ctx["run_number"],
        "run_attempt": ctx["run_attempt"],
        "job_id": str(job.pk),
        "job": job.job_id,
        "actor": actor.username,
        "actor_id": str(actor.pk),
        "event_name": ctx["event_name"],
        "runner_environment": "self-hosted",
    }
    if environment:
        claims["environment"] = environment
    return claims


def triggering_actor(run):
    """GitHub's `actor`: who triggered the run's first attempt, kept on reruns.

    An automatic run is admitted under the owner's authority, so its attempts do not name the
    person; the captured event does. Other runs name their first attempt's actor.
    """
    key = run.event_key or ""
    if key.startswith("event:"):
        event = (
            ActionEvent.objects.select_related("actor")
            .filter(pk=int(key.removeprefix("event:")), repo_id=run.repo_id)
            .first()
        )
        if event is not None and event.actor is not None:
            return event.actor
    first = run.attempts.select_related("actor", "event_actor").order_by("attempt_number").first()
    return first.event_actor or first.actor


@csrf_exempt
@require_GET
def id_token_view(request):
    """Mint one identity token for the job holding the bearer's oidc grant.

    `@actions/core` sends `GET ACTIONS_ID_TOKEN_REQUEST_URL&audience=...` with the grant as a
    bearer token and reads `value`. A grant mints at most `grants.OIDC_TOKENS_PER_GRANT` tokens.
    """
    try:
        grant = grants.authenticate_grant(request, kind="oidc", required_scope="id-token", required_level="write")
        job = grant.job
        if grants.untrusted_run(job.attempt.run):
            raise Problem(403, "actions_oidc_fork", "Runs from forks cannot request identity tokens.")
        # Configuration first, so a refusal for it does not spend the job's allowance.
        issuer()
        keys = load_keys()
        audience = _audience(request, grant.repo)
        counted = ActionGrant.objects.filter(
            pk=grant.pk, revoked_at__isnull=True, request_count__lt=grants.OIDC_TOKENS_PER_GRANT
        ).update(request_count=F("request_count") + 1)
        if not counted:
            raise Problem(403, "actions_oidc_limit", "This job has requested its maximum of identity tokens.")
        claims = job_claims(job, audience, timezone.now())
        token = sign(keys, claims)
        log(grant.repo, None, "actions.oidc_token", f"{job.pk}:{claims['jti']}:{audience}"[:200])
    except Problem as problem:
        return problem.response()
    return JsonResponse({"value": token})
