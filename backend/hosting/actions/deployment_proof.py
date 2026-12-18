"""Deployment proofs (M7f3): the platform's signed statement that a job succeeded and that this
deployment was authorized immediately before it was sent.

A destination opts in with `"deployment_proof": true`. Each POST of a deployment request to it
then carries a fresh RS256 JWT in `X-GP-Deployment-Proof`, beside the transport HMAC. The proof
is signed by the active key of a separate operator key file (`GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS`,
the same form as the OIDC key file) and lives only in memory: it is never stored, logged or shown
to members, and the job never receives it.

Header: `alg` RS256, `kid` of a key in the file, `typ` `gp-deployment+jwt`, so a job's identity
token (`typ` JWT, a different issuer and keys) never passes as a proof. Claims: `iss`
(`{GIT_PLATFORM_HTTPS_ORIGIN}/_actions/deployments`), `aud` (the receiver's exact HTTPS URL),
integer `iat`, `nbf`, `exp` (60 seconds), a fresh `jti`, integer `repository_id`, `run_id`,
`attempt`, `job_id` and `deployment_id`, and `job`, `workflow`, `job_workflow`, `commit`,
`environment`, `method`, `path` and `body_sha256` (lowercase hex SHA-256 of the exact body).

Every refusal is `Unavailable` with a detail that names no path or key material. The sender
prepares the proof before it writes the attempt, so a refusal spends nothing.
"""

import hashlib
import uuid

from django.conf import settings
from django.utils import timezone

from .. import receiver
from ..errors import Problem
from . import oidc

ISSUER_PATH = "/_actions/deployments"
TYPE = "gp-deployment+jwt"
PROOF_SECONDS = 60
LABEL = "deployment key file"


class Unavailable(Exception):
    """No proof can be signed now. `detail` is safe to show an operator."""

    def __init__(self, detail):
        super().__init__(detail)
        self.detail = detail


class Proof:
    """A signed proof in memory. Its text never appears in repr or str."""

    __slots__ = ("token",)

    def __init__(self, token):
        self.token = token

    def __repr__(self):
        return "<deployment proof>"

    __str__ = __repr__


def key_file_problem(detail):
    return Problem(503, "actions_deployment_key_file", detail)


def issuer():
    if not settings.HTTPS_ORIGIN:
        raise Unavailable("Deployment proofs need an HTTPS origin; set GIT_PLATFORM_HTTPS_ORIGIN.")
    return settings.HTTPS_ORIGIN + ISSUER_PATH


def _material(key):
    return key.public_key().public_numbers().n


def load_keys():
    """The deployment signing keys after every separation check; Unavailable otherwise.

    The OIDC key file, when configured, must be readable and share no key with this one, under
    any key ID; within this file each key ID holds a different key."""
    configured = settings.ACTIONS_DEPLOYMENT_KEYS
    if not configured:
        raise Unavailable("Deployment proofs need a key file; set GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS.")
    try:
        keys = oidc.load_ring(configured, LABEL, key_file_problem)
    except Problem as problem:
        raise Unavailable(problem.detail) from None
    materials = [_material(key) for key in keys.keys.values()]
    if len(set(materials)) != len(materials):
        raise Unavailable("The deployment key file holds the same key under two key IDs.")
    if settings.ACTIONS_OIDC_KEYS:
        try:
            shared = oidc.load_keys()
        except Problem:
            raise Unavailable(
                "The OIDC key file is configured but unusable, so the deployment keys cannot be "
                "confirmed separate from it; fix or unset GIT_PLATFORM_ACTIONS_OIDC_KEYS."
            ) from None
        if {_material(key) for key in shared.keys.values()} & set(materials):
            raise Unavailable("The deployment key file shares a key with the OIDC key file; use separate keys.")
    return keys


def jwks():
    """The public JWK set of the deployment key file, for operators to distribute to receivers."""
    return oidc.jwks(load_keys())


def claims(row, target, now):
    """The claims of one POST of request `row` to `target`; values come from stored rows."""
    deployment = row.deployment
    job = deployment.job
    attempt = job.attempt
    run = attempt.run
    seconds = int(now.timestamp())
    return {
        "iss": issuer(),
        "aud": target.url,
        "iat": seconds,
        "nbf": seconds,
        "exp": seconds + PROOF_SECONDS,
        "jti": str(uuid.uuid4()),
        "repository_id": int(deployment.repo_id),
        "run_id": int(attempt.run_id),
        "attempt": int(attempt.attempt_number),
        "job_id": int(job.pk),
        "deployment_id": int(deployment.pk),
        "job": job.job_id,
        "workflow": run.path,
        "job_workflow": (job.plan or {}).get("workflow_file") or run.path,
        "commit": deployment.sha,
        "environment": deployment.environment_name,
        "method": "POST",
        "path": target.path,
        "body_sha256": hashlib.sha256(row.body.encode()).hexdigest(),
    }


def prepare(row, target):
    """A fresh Proof for one POST of `row` to `target`, or Unavailable. Only a succeeded job's
    request is ever signed."""
    if row.deployment.job.status != "succeeded":
        raise Unavailable("Only a succeeded job's deployment request is signed.")
    keys = load_keys()
    statement = claims(row, target, timezone.now())
    try:
        token = oidc.sign(keys, statement, typ=TYPE)
    except Exception:  # Any signing fault withholds the POST; its text could name key details.
        raise Unavailable("The deployment proof could not be signed; check the deployment key file.") from None
    if not receiver.COMPACT_JWT.match(token):
        raise Unavailable("The deployment proof could not be signed; check the deployment key file.")
    return Proof(token)
