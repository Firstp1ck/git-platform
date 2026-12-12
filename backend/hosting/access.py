import base64
import hashlib
import re

from django.db.models import OuterRef, Q, Subquery

from .errors import Problem
from .models import Grant, Repository, Token

SLUG = r"[a-z0-9][a-z0-9_-]{0,63}"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def token_user(request, scheme):
    header = request.headers.get("Authorization", "")
    kind, _, value = header.partition(" ")
    if not header:
        raise Problem(401, "auth_required", "Sign in to continue.")
    invalid = Problem(401, "invalid_credentials", "Invalid credentials.")
    if kind.lower() != scheme.lower():
        raise invalid
    if scheme == "Basic":
        try:
            username, value = base64.b64decode(value, validate=True).decode("ascii").split(":", 1)
        except ValueError:
            raise invalid from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise invalid
    token = (
        Token.objects.select_related("user")
        .filter(digest=digest(value), user__is_active=True)
        .first()
    )
    if not token or (scheme == "Basic" and username != token.user.username):
        raise invalid
    return token.user


def visible(user):
    grant = Grant.objects.filter(repo_id=OuterRef("pk"), user=user)
    return (
        Repository.objects.filter(ready=True)
        .select_related("owner")
        .annotate(granted=Subquery(grant.values("role")))
        .filter(Q(owner=user) | Q(granted__isnull=False))
    )


def role(user, repo):
    return "owner" if repo.owner_id == user.pk else repo.granted


def authorized(user, *, write=False, **lookup):
    repo = visible(user).filter(**lookup).first()
    if not repo:
        raise Problem(404, "repository_not_found", "Repository not found.")
    if write and role(user, repo) == Grant.Role.READER:
        raise Problem(403, "forbidden", "Write access required.")
    return repo
