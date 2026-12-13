import base64
import hashlib
import re
from dataclasses import dataclass
from types import SimpleNamespace

from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.db.models import Exists, OuterRef, Q, Subquery

from .errors import Problem
from .models import Alias, DispatchToken, Grant, PackageToken, Repository, Star, Team, Token

SLUG = r"[a-z0-9][a-z0-9_-]{0,63}"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def auth_required():
    return Problem(401, "auth_required", "Sign in to continue.")


def invalid_credentials():
    return Problem(401, "invalid_credentials", "Invalid credentials.")


def forbidden():
    return Problem(403, "forbidden", "You do not have permission for this operation.")


@dataclass(frozen=True)
class Principal:
    user: User | None = None
    token: Token | PackageToken | DispatchToken | None = None
    session_key: str | None = None

    @property
    def external(self):
        return isinstance(self.token, DispatchToken)

    @property
    def scoped(self):
        return self.token is not None and self.token.repo_id is not None

    @property
    def read_only(self):
        return (
            self.token is not None
            and not isinstance(self.token, DispatchToken)
            and self.token.scope
            in (
                Token.Scope.READ,
                PackageToken.Scope.DOWNLOAD,
            )
        )

    def current_token(self):
        if isinstance(self.token, DispatchToken):
            return DispatchToken.objects.filter(
                pk=self.token.pk,
                digest=self.token.digest,
                repo_id=self.token.repo_id,
                workflow_id=self.token.workflow_id,
                user=self.user,
                repo__owner=self.user,
                user__is_active=True,
                revoked=False,
            )
        return type(self.token).objects.filter(
            pk=self.token.pk,
            digest=self.token.digest,
            scope=self.token.scope,
            repo_id=self.token.repo_id,
            user=self.user,
            user__is_active=True,
        )

    def revalidate(self):
        """Run inside each write transaction. Never rely on cached session data."""
        if self.token:
            if not self.current_token().exists():
                raise invalid_credentials()
        elif self.session_key:
            current = get_user(SimpleNamespace(session=SessionStore(self.session_key)))
            if current != self.user or current.password != self.user.password:
                raise auth_required()
        else:
            raise auth_required()


def principal(request, scheme="Bearer", *, packages=False, dispatch=None):
    header = request.headers.get("Authorization")
    if header is None:
        if scheme == "Bearer" and request.user.is_authenticated:
            return Principal(request.user, session_key=request.session.session_key)
        return Principal()
    kind, _, value = header.partition(" ")
    if kind.lower() != scheme.lower():
        raise invalid_credentials()
    if scheme == "Basic":
        try:
            username, value = base64.b64decode(value, validate=True).decode("ascii").split(":", 1)
        except ValueError:
            raise invalid_credentials() from None
    model = Token
    if dispatch and scheme == "Bearer" and re.fullmatch(r"run_[A-Za-z0-9_-]{43}", value):
        token = (
            DispatchToken.objects.select_related("user")
            .filter(
                digest=digest(value),
                repo_id=dispatch["pk"],
                workflow_id=dispatch["workflow_id"],
                revoked=False,
                user__is_active=True,
            )
            .first()
        )
        if not token or token.repo.owner_id != token.user_id:
            raise invalid_credentials()
        return Principal(token.user, token=token)
    if packages and scheme == "Bearer" and re.fullmatch(r"pkg_[A-Za-z0-9_-]{43}", value):
        model = PackageToken
    elif not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise invalid_credentials()
    token = (
        model.objects.select_related("user")
        .filter(digest=digest(value), user__is_active=True)
        .first()
    )
    if not token or (scheme == "Basic" and username != token.user.username):
        raise invalid_credentials()
    return Principal(token.user, token=token)


def member_condition(user):
    return (
        Q(owner=user)
        | Q(pk__in=Grant.objects.filter(user=user).values("repo_id"))
        | Q(pk__in=Team.objects.filter(teammember__user=user).values("repo_id"))
    )


def accessible(actor, *, include_public=False):
    """Lean ready-repository queryset without role annotations or owner joins."""
    repos = Repository.objects.filter(ready=True)
    public = Q(visibility=Repository.Visibility.PUBLIC)
    if actor.user is None:
        return repos.filter(public) if include_public else repos.none()
    if actor.token:
        # A grant added after revocation must never combine with an earlier
        # credential lookup, even for Git discovery and read-only requests.
        repos = repos.filter(Exists(actor.current_token()))
    allowed = member_condition(actor.user)
    if actor.scoped:
        repos = repos.filter(pk=actor.token.repo_id)
    elif include_public:
        allowed |= public
    return repos.filter(allowed)


def annotate_access(actor, rows):
    rows = rows.select_related("owner")
    if actor.user is None:
        return rows
    direct = Grant.objects.filter(repo_id=OuterRef("pk"), user=actor.user)
    teams = Team.objects.filter(repo_id=OuterRef("pk"), teammember__user=actor.user)
    return rows.annotate(
        direct=Subquery(direct.values("role")),
        team_member=Exists(teams),
        team_writer=Exists(teams.filter(role=Grant.Role.WRITER)),
    )


def repositories(actor, *, include_public=False):
    return annotate_access(actor, accessible(actor, include_public=include_public))


def public_repositories(actor):
    """Ready public repositories readable by actor without redundant membership ORs."""
    repos = Repository.objects.filter(ready=True, visibility=Repository.Visibility.PUBLIC)
    if actor.user is None:
        return repos
    if actor.token:
        repos = repos.filter(Exists(actor.current_token()))
    if actor.scoped:
        return repos.filter(pk=actor.token.repo_id).filter(member_condition(actor.user))
    return repos


def followed(actor):
    """Ready repositories that actor is a member of or has starred while readable."""
    if actor.user is None:
        return Repository.objects.none()
    repos = Repository.objects.filter(ready=True)
    if actor.token:
        repos = repos.filter(Exists(actor.current_token()))
    allowed = member_condition(actor.user)
    if actor.scoped:
        return repos.filter(pk=actor.token.repo_id).filter(allowed)
    starred_public = Q(visibility=Repository.Visibility.PUBLIC) & Q(
        pk__in=Star.objects.filter(user=actor.user).values("repo_id")
    )
    return repos.filter(allowed | starred_public)


@dataclass(frozen=True)
class Access:
    role: str
    can_collaborate: bool
    can_push: bool
    can_administer: bool
    can_request_access: bool


def permissions_from_fields(actor, owner_id, direct, team_member, team_writer):
    role = "visitor"
    if actor.user is not None:
        if owner_id == actor.user.pk:
            role = "owner"
        elif direct == Grant.Role.WRITER or team_writer:
            role = "writer"
        elif direct or team_member:
            role = "reader"
        if actor.read_only:
            role = "reader"
        elif actor.scoped and role == "owner":
            role = "writer"
    return Access(
        role=role,
        can_collaborate=role != "visitor" and not actor.read_only,
        can_push=role in ("writer", "owner"),
        can_administer=role == "owner",
        can_request_access=role == "visitor" and actor.user is not None and not actor.scoped,
    )


def permissions(actor, repo):
    if actor.user is None:
        return permissions_from_fields(actor, None, None, False, False)
    if repo.owner_id == actor.user.pk:
        return permissions_from_fields(actor, repo.owner_id, None, False, False)
    return permissions_from_fields(
        actor, repo.owner_id, repo.direct, repo.team_member, repo.team_writer
    )


def named(owner, name):
    aliases = Alias.objects.filter(owner__username=owner, name=name)
    return Q(owner__username=owner) & (Q(name=name) | Q(pk__in=aliases.values("repo_id")))


def unrestricted(actor):
    if actor.user is None:
        raise auth_required()
    if actor.scoped:
        raise forbidden()


def authorized(actor, *conditions, capability=None, **lookup):
    if capability and actor.user is None:
        raise auth_required()
    repo = (
        repositories(actor, include_public=True)
        .select_related("mode_record")
        .filter(*conditions, **lookup)
        .first()
    )
    if not repo:
        if actor.user is None:
            raise auth_required()
        if actor.token:
            actor.revalidate()
        raise Problem(404, "repository_not_found", "Repository not found.")
    from .git import checked_mode

    checked_mode(repo)
    if capability and not getattr(permissions(actor, repo), capability):
        raise forbidden()
    return repo


def reauthorize(actor, repo, capability):
    actor.revalidate()
    return authorized(actor, pk=repo.pk, capability=capability)
