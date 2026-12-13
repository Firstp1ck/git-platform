import hmac
import math
import secrets

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .access import digest, invalid_credentials
from .errors import LIST_LIMIT, Limit, Problem
from .models import Issuance, PackageToken, Recovery, Throttle, Token

WINDOW_SECONDS = 60
ATTEMPT_LIMIT = 5
BUCKETS = 4096
PACKAGE_TOKEN_LIMIT = 100


class RateLimited(Problem):
    def __init__(self, remaining):
        super().__init__(429, "rate_limited", "Try again in a minute.")
        self.retry_after = max(1, math.ceil(remaining))

    def response(self):
        response = super().response()
        response["Retry-After"] = str(self.retry_after)
        return response


@transaction.atomic
def reserve(username):
    key = hmac.digest(settings.SECRET_KEY.encode(), username.encode(), "sha256")
    bucket = int.from_bytes(key, "big") % BUCKETS
    now = timezone.now()
    slot = Throttle.objects.filter(pk=bucket).first()
    if slot is None:
        slot = Throttle(bucket=bucket, started=now, attempts=0)
    remaining = WINDOW_SECONDS - (now - slot.started).total_seconds()
    if remaining <= 0:
        slot.started = now
        slot.attempts = 0
    if slot.attempts >= ATTEMPT_LIMIT:
        raise RateLimited(remaining)
    slot.attempts += 1
    slot.save()
    return slot


def release(slot):
    Throttle.objects.filter(pk=slot.pk, started=slot.started).update(attempts=F("attempts") - 1)


def login_user(username, password):
    slot = reserve(username)
    user = User.objects.filter(username=username).first()
    # Do comparable work on misses. A password check must never save a stale
    # hash over a concurrent recovery, including during a hasher upgrade.
    if user is None:
        make_password(password)
        raise invalid_credentials()
    if not check_password(password, user.password) or not user.is_active:
        raise invalid_credentials()
    return user, slot


def confirm(actor, password):
    slot = reserve(actor.user.username)
    if not check_password(password, actor.user.password):
        raise Problem(403, "invalid_password", "Check your current password.")
    # Commit separately so a subsequent business error doesn't spend a slot.
    release(slot)


def reserve_issuance(user, identifier):
    issuance = None
    if identifier is not None:
        issuance, created = Issuance.objects.get_or_create(user=user, identifier=identifier)
        if not created:
            raise Problem(409, "request_id_conflict", "The issuance ID was already used.")
    return issuance


def issue_token(user, *, repo=None, scope=Token.Scope.ACCOUNT, identifier=None):
    """Issue under the caller's transaction so reuse and capacity are serialized."""
    issuance = reserve_issuance(user, identifier)
    packages = scope in PackageToken.Scope.values
    model = PackageToken if packages else Token
    limit = PACKAGE_TOKEN_LIMIT if packages else LIST_LIMIT
    if model.objects.filter(user=user).count() >= limit:
        raise Limit()
    secret = ("pkg_" if packages else "") + secrets.token_urlsafe(32)
    token = model.objects.create(
        user=user, repo=repo, scope=scope, digest=digest(secret), issuance=issuance
    )
    return token, secret


@transaction.atomic
def revoke_all(user):
    user.token_set.all().delete()
    user.spacetoken_set.filter(revoked=False).update(revoked=True)
    user.packagetoken_set.all().delete()
    user.dispatchtoken_set.filter(revoked=False).update(revoked=True)


def replace_code(user):
    secret = secrets.token_urlsafe(32)
    Recovery.objects.update_or_create(user=user, defaults={"digest": digest(secret)})
    return secret


def recover_account(username, code, password):
    slot = reserve(username)
    matching = Recovery.objects.filter(
        user__username=username, user__is_active=True, digest=digest(code)
    )
    if not matching.exists():
        raise invalid_credentials()
    encoded = make_password(password)
    with transaction.atomic():
        recovery = matching.select_related("user").first()
        if recovery is None:
            raise invalid_credentials()
        user = recovery.user
        recovery.delete()
        # Django verifies the current password-derived auth hash on every session.
        user.password = encoded
        user.save(update_fields=["password"])
        revoke_all(user)
        release(slot)
