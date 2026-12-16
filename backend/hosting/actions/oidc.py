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
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from ..errors import Problem
from . import keyfile

ISSUER_PATH = "/_actions/oidc"
MAX_KEYS = 4
KEY_SIZES = (3072, 4096)
NEW_KEY_SIZE = 3072
ALGORITHM = "RS256"
CLAIMS_SUPPORTED = (
    "iss", "aud", "sub", "jti", "iat", "nbf", "exp",
    "repository", "repository_id", "repository_owner", "repository_owner_id",
    "ref", "ref_type", "sha", "workflow", "workflow_ref", "job_workflow_ref",
    "run_id", "run_number", "run_attempt", "actor", "actor_id", "event_name",
    "environment", "runner_environment",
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
    active, entries = keyfile.read(
        configured, "OIDC key file", key_file_problem, max_keys=MAX_KEYS, value_form="PEM strings"
    )
    keys = {}
    for kid, pem in entries.items():
        try:
            keys[kid] = parse_key(pem)
        except (ValueError, TypeError):
            raise key_file_problem(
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


def sign(keys, claims):
    """A compact RS256 JWT of `claims` under the active key."""
    header = {"alg": ALGORITHM, "kid": keys.active, "typ": "JWT"}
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
