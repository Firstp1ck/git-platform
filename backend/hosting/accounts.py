from uuid import UUID

from django.contrib.auth import login, logout
from django.contrib.auth.models import User
from django.db import transaction
from django.middleware.csrf import get_token

from . import credentials
from .access import auth_required, authorized, forbidden, invalid_credentials
from .api import endpoint, fields, newest
from .collaboration import cursor, positive
from .errors import invalid, missing
from .models import PackageToken, Token


@endpoint("GET", atomic_read=True)
def identity(request):
    token = request.principal.token
    if token is None:
        raise forbidden()
    fields(request)
    if request.body:
        raise invalid()
    return {"user": request.user.username, "scope": token.scope, "repo_id": token.repo_id}


@endpoint("GET", "POST", anonymous=True)
def session(request, action):
    if action == "session" and request.method == "GET":
        if request.principal.scoped:
            raise forbidden()
    elif action == "login" and request.method == "POST":
        if request.principal.token:
            raise forbidden()
        user, slot = credentials.login_user(**fields(request, "username", "password"))
        with transaction.atomic():
            if not User.objects.filter(pk=user.pk, is_active=True, password=user.password).exists():
                raise invalid_credentials()
            credentials.release(slot)
            login(request, user)
    elif action == "logout" and request.method == "POST":
        if request.principal.token:
            raise forbidden()
        if not request.principal.user:
            raise auth_required()
        fields(request)
        with transaction.atomic():
            request.principal.revalidate()
            logout(request)
    else:
        raise missing()
    return {
        "user": request.user.username if request.user.is_authenticated else None,
        "csrf": get_token(request),
    }


def token_data(token):
    return {
        "id": token.pk,
        "repo_id": token.repo_id,
        "scope": token.scope,
        "issuance_id": token.issuance.identifier if token.issuance else None,
    }


def confirmed(request, *keys):
    if request.principal.token:
        raise forbidden()
    if request.META.get("QUERY_STRING"):
        raise invalid()
    data = fields(request, "password", *keys)
    credentials.confirm(request.principal, data.pop("password"))
    return data


@endpoint("GET", "POST", atomic_read=True)
def tokens(request, packages=False):
    rows = request.user.packagetoken_set if packages else request.user.token_set
    if request.method == "GET":
        if request.principal.scoped:
            raise forbidden()
        return newest(rows.select_related("issuance"), cursor(request), token_data)
    data = confirmed(request, "repo_id", "scope", "issuance_id")
    with transaction.atomic():
        actor = request.principal
        actor.revalidate()
        scope = data["scope"]
        read, write = (
            (PackageToken.Scope.DOWNLOAD, PackageToken.Scope.PUBLISH)
            if packages
            else (Token.Scope.READ, Token.Scope.WRITE)
        )
        if scope not in (read, write):
            raise invalid()
        try:
            identifier = UUID(data["issuance_id"])
        except ValueError:
            raise invalid("Expected a UUID issuance ID.") from None
        capability = "can_push" if scope == write else "can_collaborate"
        repo = authorized(actor, pk=positive(data["repo_id"]), capability=capability)
        token, secret = credentials.issue_token(
            actor.user, repo=repo, scope=scope, identifier=identifier
        )
        return {**token_data(token), "token": secret}


@endpoint("POST")
def revoke(request, token_id, packages=False):
    confirmed(request)
    with transaction.atomic():
        request.principal.revalidate()
        rows = request.user.packagetoken_set if packages else request.user.token_set
        if not rows.filter(pk=positive(token_id)).delete()[0]:
            raise missing()
    return {"ok": True}


@endpoint("POST")
def recovery(request):
    confirmed(request)
    with transaction.atomic():
        request.principal.revalidate()
        return {"code": credentials.replace_code(request.user)}


@endpoint("POST", anonymous=True)
def recover(request):
    if request.principal.token:
        raise forbidden()
    if request.META.get("QUERY_STRING"):
        raise invalid()
    data = fields(request, "username", "code", "password")
    if not 12 <= len(data["password"]) <= 256 or not data["password"].strip():
        raise invalid("Use a nonblank password of 12–256 characters.")
    credentials.recover_account(**data)
    return {"ok": True}
