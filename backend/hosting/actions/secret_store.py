"""Encrypted storage for Actions secrets.

Secrets follow GitHub's rules: variable-style names stored upper-cased, values of at most 48 KB,
at most 100 per repository and 100 per environment, and an environment secret overriding a
repository secret of the same name. Values are never returned by any route. Each row holds
AES-256-GCM ciphertext under one key of the operator's key file, whose associated data names the
scope, repository, environment, name and version, so ciphertext moved to another row or version
fails to decrypt.

The key file (`GIT_PLATFORM_ACTIONS_SECRET_KEYS`) is JSON `{"active": id, "keys": {id: base64}}`
outside the data directory, readable by the service account only. It is read on each use and
refused whole when malformed. `rewrap` moves secrets to the active key without changing their
versions; `status` names secrets whose key left the file, which an administrator must write again.
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..errors import Problem, invalid, missing
from ..membership import log
from ..models import (
    ACTION_SECRET_NONCE_BYTES,
    ACTION_SECRETS_PER_SCOPE,
    ACTION_VARIABLE_VALUE_BYTES,
    ActionEnvironmentGate,
    ActionEnvironmentSecret,
    ActionSecret,
    ActionSettingsClock,
)
from . import environments, grants
from . import variables as repo_variables
from .variables import next_revision

KEY_FILE_BYTES = 64 * 1024
MAX_KEYS = 16
REWRAP_BATCH = 100
_KEY_ID = re.compile(r"[a-z0-9-]{1,32}\Z")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,18})\Z")
_AAD_LABEL = "git-platform/actions-secret/v1"
_RECEIPT_LABEL = b"git-platform/actions-secret-receipt/v1\0"


@dataclass(frozen=True)
class Keys:
    active: str
    keys: dict

    def receipt_digest(self, value):
        """A keyed digest of a submitted value for the request receipt. Keyed with the active
        key, which never enters the database, so a receipt cannot confirm guesses offline."""
        return hmac.new(self.keys[self.active], _RECEIPT_LABEL + value.encode(), hashlib.sha256).hexdigest()


def _key_file_problem(detail):
    return Problem(503, "actions_secrets_key_file", detail)


def _unique_members(pairs):
    """A JSON object, refusing duplicate names so no reader can pick a different key."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate member name")
    return data


def load_keys():
    """Read and check the operator's key file; 503 when absent, unsafe or malformed."""
    configured = settings.ACTIONS_SECRET_KEYS
    if not configured:
        raise Problem(
            503,
            "actions_secrets_unconfigured",
            "Actions secrets need a key file; the operator sets GIT_PLATFORM_ACTIONS_SECRET_KEYS.",
        )
    path = Path(configured)
    if not path.is_absolute() or path.resolve().is_relative_to(settings.DATA):
        raise _key_file_problem("The secret key file must be an absolute path outside the data directory.")
    try:
        # Non-blocking, so a FIFO or device at the path fails the regular-file check below
        # instead of holding the request's write transaction open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise _key_file_problem("The secret key file cannot be opened.") from None
    try:
        # Checked on the descriptor before fdopen, which raises IsADirectoryError for a directory.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise _key_file_problem(
                "The secret key file must be a regular file owned by the service account, without "
                "group or other permissions."
            )
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(KEY_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > KEY_FILE_BYTES:
        raise _key_file_problem("The secret key file is too large.")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_members)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _key_file_problem("The secret key file is not JSON with unique member names.") from None
    if not isinstance(data, dict) or set(data) != {"active", "keys"}:
        raise _key_file_problem('The secret key file holds exactly "active" and "keys".')
    active, entries = data["active"], data["keys"]
    if not isinstance(entries, dict) or not 1 <= len(entries) <= MAX_KEYS:
        raise _key_file_problem(f'"keys" maps 1 to {MAX_KEYS} key IDs to keys.')
    keys = {}
    for key_id, encoded in entries.items():
        if not _KEY_ID.match(key_id) or not isinstance(encoded, str):
            raise _key_file_problem("Key IDs hold 1 to 32 of a-z, 0-9 and -; keys are base64 strings.")
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise _key_file_problem("Keys are standard base64.") from None
        if len(key) != 32:
            raise _key_file_problem("Each key holds 32 bytes.")
        keys[key_id] = key
    if not isinstance(active, str) or active not in keys:
        raise _key_file_problem('"active" names one of the keys.')
    return Keys(active, keys)


def _aad(scope, repo_id, environment_id, name, version):
    return json.dumps([_AAD_LABEL, scope, repo_id, environment_id, name, version], separators=(",", ":")).encode()


def _row_aad(row):
    if isinstance(row, ActionEnvironmentSecret):
        return _aad("environment", row.repo_id, row.environment_id, row.name, row.version)
    return _aad("repository", row.repo_id, 0, row.name, row.version)


def encrypt(keys, value, aad):
    nonce = os.urandom(ACTION_SECRET_NONCE_BYTES)
    return keys.active, nonce, AESGCM(keys.keys[keys.active]).encrypt(nonce, value.encode(), aad)


def decrypt(keys, row):
    """The plaintext of one stored secret. Raises KeyError when its key left the file and
    InvalidTag when the row's ciphertext does not belong to its identity and version."""
    key = keys.keys[row.key_id]
    return AESGCM(key).decrypt(bytes(row.nonce), bytes(row.ciphertext), _row_aad(row)).decode()


UNAVAILABLE = "secrets_unavailable"


@dataclass(frozen=True)
class Delivery:
    """The secrets a job's permit carries, or why the job may not launch (`refused`)."""

    values: dict
    refused: str | None = None


def repository_sources(job):
    """{name the job reads: repository secret it comes from}.

    A top-level job reads repository secrets under their own names. A job inside a called
    workflow reads only what its caller passes, recorded in its plan as `secret_sources`; a plan
    without that map, including one stored before it existed, reads no repository secret.
    """
    plan = job.plan or {}
    names = plan.get("secrets") or []
    if getattr(job, "call_path", ".") in ("", "."):
        return {name: name for name in names}
    sources = plan.get("secret_sources")
    if not isinstance(sources, dict):
        return {}
    return {name: sources[name] for name in names if isinstance(sources.get(name), str)}


def deliver(job):
    """Decrypt the secrets a job's plan names, for its launch permit.

    The caller has rechecked the job's authority and environment gate in the same transaction,
    so the gate's environment is at its approved revision. Repository values follow
    `repository_sources`; an environment secret of the job's own environment overrides them by
    the name the job reads. A name with neither is left out and reads as empty. A fork run gets
    none. A key file problem or a secret that no longer decrypts refuses the
    launch instead of handing the job an empty value.
    """
    names = list((job.plan or {}).get("secrets") or [])
    if not names or (job.plan or {}).get("event_trust") == grants.UNTRUSTED_FORK:
        return Delivery({})
    if grants.untrusted_run(job.attempt.run):
        return Delivery({})
    try:
        keys = load_keys()
    except Problem:
        return Delivery({}, UNAVAILABLE)
    rows = {}
    sources = repository_sources(job)
    by_source = {r.name: r for r in ActionSecret.objects.filter(repo_id=job.repo_id, name__in=set(sources.values()))}
    rows.update((name, by_source[source]) for name, source in sources.items() if source in by_source)
    environment_pk = ActionEnvironmentGate.objects.filter(job_id=job.pk).values_list("environment_pk", flat=True).first()
    if environment_pk is not None:
        environment_rows = ActionEnvironmentSecret.objects.filter(
            environment_id=environment_pk, repo_id=job.repo_id, name__in=names
        )
        rows.update((r.name, r) for r in environment_rows)
    values = {}
    for name, row in sorted(rows.items()):
        try:
            values[name] = decrypt(keys, row)
        except (KeyError, InvalidTag, UnicodeDecodeError):
            return Delivery({}, UNAVAILABLE)
    return Delivery(values)


def submission_digest_value(keys, data):
    """The submitted fields with the value replaced by its keyed digest."""
    return {**data, "value": keys.receipt_digest(data["value"])}


def _check_value(value):
    if not value or len(value.encode()) > ACTION_VARIABLE_VALUE_BYTES or "\0" in value:
        raise invalid(f"Secret values hold 1 to {ACTION_VARIABLE_VALUE_BYTES} bytes and no NUL character.")


def _version(text):
    if not _VERSION.match(text):
        raise invalid("Expected the secret's current version, or 0 to create it.")
    return int(text)


def _conflict():
    return Problem(409, "actions_secret_conflict", "The secret changed since that version; reload it and retry.")


def _limit(scope):
    return Problem(409, "actions_secret_limit", f"A {scope} holds at most {ACTION_SECRETS_PER_SCOPE} secrets.")


def _serialize(row):
    return {
        "name": row.name,
        "version": row.version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "updated_by": row.updated_by.username,
    }


# --------------------------------------------------------------------------- repository secrets


def listing(repo):
    rows = ActionSecret.objects.filter(repo=repo).select_related("updated_by").order_by("name")
    return {"items": [_serialize(row) for row in rows]}


def write(repo, user, keys, name, value, version):
    """Create the secret (`version` "0") or replace the value of its current `version`.

    Run inside the request's write transaction. The new version is the repository's next settings
    revision. Returns the name and version only, so the stored receipt never holds the value.
    """
    name, expected = repo_variables.canonical_name(name), _version(version)
    _check_value(value)
    now = timezone.now()
    row = ActionSecret.objects.filter(repo=repo, name=name).first()
    if expected == 0:
        if row is not None:
            raise _conflict()
        if ActionSecret.objects.filter(repo=repo).count() >= ACTION_SECRETS_PER_SCOPE:
            raise _limit("repository")
        revision = next_revision(repo)
        key_id, nonce, ciphertext = encrypt(keys, value, _aad("repository", repo.pk, 0, name, revision))
        ActionSecret.objects.create(
            repo=repo,
            name=name,
            version=revision,
            key_id=key_id,
            nonce=nonce,
            ciphertext=ciphertext,
            updated_by=user,
            created_at=now,
            updated_at=now,
        )
        log(repo, user, "Create Actions secret", name)
    else:
        if row is None or row.version != expected:
            raise _conflict()
        revision = next_revision(repo)
        key_id, nonce, ciphertext = encrypt(keys, value, _aad("repository", repo.pk, 0, name, revision))
        updated = ActionSecret.objects.filter(pk=row.pk, version=expected).update(
            version=revision,
            key_id=key_id,
            nonce=nonce,
            ciphertext=ciphertext,
            updated_by=user,
            updated_at=max(now, row.updated_at),
        )
        if updated != 1:
            raise _conflict()
        log(repo, user, "Update Actions secret", name)
    return {"name": name, "version": revision}


def delete(repo, user, name, version):
    """Delete the secret at its current `version`; needs no key, so a lost-key secret can go."""
    name, expected = repo_variables.canonical_name(name), _version(version)
    deleted, _ = ActionSecret.objects.filter(repo=repo, name=name, version=expected).delete()
    if deleted != 1:
        raise _conflict()
    log(repo, user, "Delete Actions secret", name)
    return {"name": name, "deleted": True}


# --------------------------------------------------------------------------- environment secrets


def _environment(repo, name, version):
    """The environment at `version` (its version, not a secret's), or the conflict."""
    expected = _version(version)
    env = environments._find(repo, name)
    if env is None:
        raise missing()
    if expected != env.version:
        raise environments._conflict()
    return env


def environment_listing(repo, name):
    env = environments._find(repo, name)
    if env is None:
        raise missing()
    rows = ActionEnvironmentSecret.objects.filter(environment=env).select_related("updated_by").order_by("name")
    return {"environment": env.name, "version": env.version, "items": [_serialize(row) for row in rows]}


def environment_write(repo, user, keys, name, secret, value, version):
    """Create or replace an environment secret while the environment is at `version`.

    Run inside the request's write transaction. The write advances the environment's version (in
    SQL), so jobs waiting on it fail as invalidated; the secret takes that new version. Returns
    names and the environment's new version only.
    """
    secret = repo_variables.canonical_name(secret)
    _check_value(value)
    env = _environment(repo, name, version)
    rows = ActionEnvironmentSecret.objects.filter(environment=env)
    row = rows.filter(name=secret).first()
    if row is None and rows.count() >= ACTION_SECRETS_PER_SCOPE:
        raise _limit("environment")
    # The AFTER trigger gives the environment the clock's next revision; the row carries it.
    revision = ActionSettingsClock.objects.get(repo=repo).revision + 1
    key_id, nonce, ciphertext = encrypt(keys, value, _aad("environment", repo.pk, env.pk, secret, revision))
    now = timezone.now()
    if row is None:
        ActionEnvironmentSecret.objects.create(
            environment=env,
            repo=repo,
            name=secret,
            version=revision,
            key_id=key_id,
            nonce=nonce,
            ciphertext=ciphertext,
            updated_by=user,
            created_at=now,
            updated_at=now,
        )
        action = "Create Actions environment secret"
    else:
        ActionEnvironmentSecret.objects.filter(pk=row.pk).update(
            version=revision,
            key_id=key_id,
            nonce=nonce,
            ciphertext=ciphertext,
            updated_by=user,
            updated_at=max(now, row.updated_at),
        )
        action = "Update Actions environment secret"
    environments._end_waiting(env.pk, now)
    env.refresh_from_db(fields=["version"])
    if env.version != revision:
        raise RuntimeError("The environment secret's version must equal the environment's new version.")
    log(repo, user, action, f"{env.name} {secret}"[:200])
    return {"environment": env.name, "name": secret, "version": env.version}


def environment_delete(repo, user, name, secret, version):
    """Delete an environment secret while the environment is at `version`."""
    secret = repo_variables.canonical_name(secret)
    env = _environment(repo, name, version)
    deleted, _ = ActionEnvironmentSecret.objects.filter(environment=env, name=secret).delete()
    if deleted != 1:
        raise missing()
    environments._end_waiting(env.pk, timezone.now())
    env.refresh_from_db(fields=["version"])
    log(repo, user, "Delete Actions environment secret", f"{env.name} {secret}"[:200])
    return {"environment": env.name, "name": secret, "version": env.version, "deleted": True}


# --------------------------------------------------------------------------- key rotation


def status(keys):
    """Secret counts per key ID, and the secrets whose key is not in the file."""
    counts, lost = {}, []
    for model, scope in ((ActionSecret, "repository"), (ActionEnvironmentSecret, "environment")):
        rows = model.objects.order_by("pk").values_list("pk", "repo_id", "name", "key_id")
        for pk, repo_id, name, key_id in rows.iterator(chunk_size=REWRAP_BATCH):
            counts[key_id] = counts.get(key_id, 0) + 1
            if key_id not in keys.keys:
                lost.append({"scope": scope, "id": pk, "repo_id": repo_id, "name": name, "key_id": key_id})
    return {"active": keys.active, "keys": dict(sorted(counts.items())), "lost": lost}


def rewrap(keys, *, batch=REWRAP_BATCH):
    """Encrypt every secret not under the active key again under it, keeping its version.

    Each batch is its own transaction and each row update is conditional on the row being
    unchanged, so an interrupted or concurrent run is safe to repeat. Rows whose key is missing
    are skipped and reported by `status`; a row that fails to decrypt is counted, never changed.
    """
    if not 1 <= batch <= 1000:
        raise ValueError("batch must be between 1 and 1000")
    summary = {"rewrapped": 0, "missing_key": 0, "undecryptable": 0}
    for model in (ActionSecret, ActionEnvironmentSecret):
        after = 0
        while True:
            with transaction.atomic():
                rows = list(model.objects.filter(pk__gt=after).exclude(key_id=keys.active).order_by("pk")[:batch])
                for row in rows:
                    after = row.pk
                    if row.key_id not in keys.keys:
                        summary["missing_key"] += 1
                        continue
                    try:
                        value = decrypt(keys, row)
                    except InvalidTag:
                        summary["undecryptable"] += 1
                        continue
                    key_id, nonce, ciphertext = encrypt(keys, value, _row_aad(row))
                    summary["rewrapped"] += model.objects.filter(
                        pk=row.pk, version=row.version, key_id=row.key_id, nonce=row.nonce
                    ).update(key_id=key_id, nonce=nonce, ciphertext=ciphertext)
            if len(rows) < batch:
                break
    return summary
