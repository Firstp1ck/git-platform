import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from urllib.parse import parse_qsl

from django.db import connection, transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt, csrf_protect

from . import proposal_store, reviews
from .access import (
    SLUG,
    auth_required,
    authorized,
    forbidden,
    permissions,
    permissions_from_fields,
    principal,
    repositories,
)
from .browse import branches, browse
from .errors import JSON_LIMIT, LIST_LIMIT, Limit, Problem, bounded, invalid, missing
from .git import initialize
from .models import Alias, Estimate, Repository
from .participation import can_comment, eligible, sources, visibility_changed

ID = r"[1-9][0-9]{0,17}"
PAGE_SIZE = 50
PROJECTION_LIMIT = 25
PROJECTION_QUERY = ("before", "fields", "limit")
REPO_COLUMNS = {"id": "id", "owner": "owner__username", "name": "name", "visibility": "visibility"}
REPO_FIELDS = (
    *REPO_COLUMNS,
    "role",
    "can_collaborate",
    "can_push",
    "can_administer",
    "can_request_access",
    "clone_url",
)
PULL_FIELDS = {
    "author": "author__username",
    "base": "base",
    "body": "body",
    "created_at": "created_at",
    "head": "head",
    "number": "number",
    "state": "lifecycle__state",
    "title": "title",
}


def positive(value):
    if not re.fullmatch(ID, value):
        raise invalid("Expected a positive decimal number of up to 18 digits.")
    return int(value)


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise invalid()
    return data


def fields(request, *keys):
    if request.method == "GET":
        # QueryDict replaces invalid UTF-8, which could search for or
        # select a different string than the one the caller supplied.
        try:
            query = request.META.get("QUERY_STRING", "").encode("latin1").decode("utf-8")
            if re.search(r"%(?![0-9a-fA-F]{2})", query):
                raise invalid()
            values = unique_fields(
                parse_qsl(
                    query,
                    keep_blank_values=True,
                    strict_parsing=True,
                    errors="strict",
                    max_num_fields=len(keys),
                )
            )
        except ValueError:
            raise invalid() from None
    else:
        values = json_object(request)
    return string_fields(values, keys)


def optional_fields(request, *required, optional):
    return fields(request, *required, *(key for key in optional if key in request.GET))


def json_object(request):
    if request.content_type != "application/json":
        raise invalid("Expected a JSON object.")
    if len(request.body) > JSON_LIMIT:
        raise Limit()
    try:
        values = json.loads(request.body.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise invalid() from None
    if not isinstance(values, dict):
        raise invalid()
    return values


def string_fields(values, keys):
    if not isinstance(values, dict) or set(values) != set(keys):
        raise invalid()
    for value in values.values():
        if not isinstance(value, str) or "\0" in value or re.search(r"[\ud800-\udfff]", value):
            raise invalid()
    return values


@contextmanager
def read_snapshot():
    """Consistent read-only SQLite snapshot without acquiring the writer lock."""
    if connection.vendor != "sqlite" or connection.in_atomic_block:
        with transaction.atomic():
            yield
        return
    # SQLite initializes transaction_mode when this worker first connects.
    connection.ensure_connection()
    previous = connection.transaction_mode
    connection.transaction_mode = "DEFERRED"
    try:
        with transaction.atomic():
            yield
    finally:
        connection.transaction_mode = previous


def endpoint(
    *methods,
    post="can_collaborate",
    atomic_post=False,
    atomic_read=False,
    admin=False,
    anonymous=False,
    packages=False,
    member=False,
    allow_dispatch=False,
    manual_repo=False,
):
    def decorate(view):
        @wraps(view)
        def dispatch(request, **params):
            if request.method not in methods:
                raise missing()
            if atomic_post and request.method == "POST":
                with transaction.atomic():
                    if request.principal.user is not None:
                        request.principal.revalidate()
                    result = respond(request, params)
            elif atomic_read and request.method == "GET":
                with read_snapshot():
                    if request.principal.user is not None:
                        request.principal.revalidate()
                    result = respond(request, params)
            else:
                result = respond(request, params)
            return result if isinstance(result, HttpResponse) else JsonResponse(result)

        def respond(request, params):
            if "pk" in params and not manual_repo:
                capability = post if request.method == "POST" else None
                if admin:
                    capability = "can_administer"
                params["repo"] = authorized(
                    request.principal, capability=capability, pk=int(params.pop("pk"))
                )
                if member and permissions(request.principal, params["repo"]).role == "visitor":
                    raise forbidden()
            if "number" in params:
                params["number"] = int(params["number"])
            return view(request, **params)

        protected = csrf_protect(dispatch)

        @csrf_exempt
        @wraps(view)
        def authenticate_request(request, **params):
            actor = request.principal = (
                principal(request, dispatch=params)
                if allow_dispatch and request.method == "POST"
                else principal(request, packages=True)
                if packages
                else principal(request)
            )
            if actor.token:
                request.user = actor.user
                return dispatch(request, **params)
            public_read = (
                not manual_repo
                and "pk" in params
                and request.method == "GET"
                and not admin
                and not member
            )
            if actor.user is None and not (anonymous or public_read):
                raise auth_required()
            return protected(request, **params)

        authenticate_request.methods = methods
        return authenticate_request

    return decorate


def repo_row_data(
    actor, git_base, pk, owner_id, owner, name, visibility, direct, team_member, team_writer
):
    access = permissions_from_fields(actor, owner_id, direct, team_member, team_writer)
    return {
        "id": pk,
        "owner": owner,
        "name": name,
        "visibility": visibility,
        "role": access.role,
        "can_collaborate": access.can_collaborate,
        "can_push": access.can_push,
        "can_administer": access.can_administer,
        "can_request_access": access.can_request_access,
        "clone_url": f"{git_base}{owner}/{name}.git",
    }


def repo_data(request, repo, *, git_base=None):
    owner = repo.owner.username
    access = permissions(request.principal, repo)
    clone_url = (
        f"{git_base}{owner}/{repo.name}.git"
        if git_base is not None
        else request.build_absolute_uri(f"/git/{owner}/{repo.name}.git")
    )
    return {
        "id": repo.pk,
        "owner": owner,
        "name": repo.name,
        "visibility": repo.visibility,
        "role": access.role,
        "can_collaborate": access.can_collaborate,
        "can_push": access.can_push,
        "can_administer": access.can_administer,
        "can_request_access": access.can_request_access,
        "clone_url": clone_url,
    }


def items(query, serializer):
    return {"items": [serializer(row) for row in bounded(list(query[: LIST_LIMIT + 1]))]}


def newest(rows, before, serialize, *, page_size=PAGE_SIZE):
    if before is not None:
        rows = rows.filter(pk__lt=before)
    result = list(rows.order_by("-pk")[: page_size + 1])
    return {
        "next": result[page_size - 1].pk if len(result) > page_size else None,
        "items": [serialize(row) for row in result[:page_size]],
    }


@dataclass(frozen=True)
class Projection:
    before: int | None
    limit: int
    selected: tuple[str, ...]

    @classmethod
    def parse(cls, request, allowed):
        data = optional_fields(request, optional=PROJECTION_QUERY)
        before = positive(data["before"]) if "before" in data else None
        limit = positive(data["limit"]) if "limit" in data else PROJECTION_LIMIT
        selected = tuple(data["fields"].split(",")) if "fields" in data else tuple(allowed)
        names = set(selected)
        if limit > PROJECTION_LIMIT or len(names) != len(selected) or names.difference(allowed):
            raise invalid()
        return cls(before, limit, selected)

    def values(self, rows, key, columns):
        if self.before is not None:
            rows = rows.filter(**{key + "__lt": self.before})
        # Keep the cursor in the query even when omitted from the response.
        names = {key, *(columns[field] for field in self.selected)}
        page = list(rows.order_by("-" + key).values(*sorted(names))[: self.limit + 1])
        return {
            "next": page[self.limit - 1][key] if len(page) > self.limit else None,
            "items": [
                {field: row[columns[field]] for field in self.selected}
                for row in page[: self.limit]
            ],
        }


def available_name(owner, name, *, allow_unfinished=False):
    taken = Repository.objects.filter(owner=owner, name=name)
    if allow_unfinished:
        taken = taken.exclude(ready=False, fork__isnull=True)
    if taken.exists() or Alias.objects.filter(owner=owner, name=name).exists():
        raise repo_exists()


def repo_exists():
    return Problem(409, "repo_exists", "You already own a repository with this name.")


@endpoint("GET", "POST")
def repos(request):
    if request.method == "GET":
        actor = request.principal
        rows = repositories(actor)
        if not request.META.get("QUERY_STRING"):
            git_base = request.build_absolute_uri("/git/")
            tuples = bounded(
                list(
                    rows.order_by("pk").values_list(
                        "pk",
                        "owner_id",
                        "owner__username",
                        "name",
                        "visibility",
                        "direct",
                        "team_member",
                        "team_writer",
                    )[: LIST_LIMIT + 1]
                )
            )
            return {"items": [repo_row_data(actor, git_base, *row) for row in tuples]}
        page = Projection.parse(request, REPO_FIELDS)
        if set(page.selected) <= REPO_COLUMNS.keys():
            return page.values(rows, "id", REPO_COLUMNS)

        git_base = request.build_absolute_uri("/git/")

        def project(repo):
            data = repo_data(request, repo, git_base=git_base)
            return {key: data[key] for key in page.selected}

        return newest(
            rows.only("owner__username", "name", "visibility"),
            page.before,
            project,
            page_size=page.limit,
        )
    if request.principal.scoped:
        raise forbidden()
    name = fields(request, "name")["name"]
    if not re.fullmatch(SLUG, name):
        raise invalid("Use a lowercase repository slug of 1–64 characters.")
    with transaction.atomic():
        request.principal.revalidate()
        available_name(request.user, name, allow_unfinished=True)
        repo, _ = Repository.objects.get_or_create(owner=request.user, name=name)
    initialize(repo)
    with transaction.atomic():
        request.principal.revalidate()
        if not Repository.objects.filter(pk=repo.pk, owner=request.user, ready=False).update(
            ready=True
        ):
            raise repo_exists()
        Estimate.objects.create(repo=repo, visibility_version=repo.visibility_version, tip="")
        return repo_data(request, repo)


@endpoint("GET")
def repository(request, repo, view=None):
    if view == "branches":
        return {"items": branches(repo)}
    if view:
        return browse(repo, view=view, **fields(request, "ref", "path"))
    return repo_data(request, repo)


def submission_data(row):
    return {"author": row.author.username, "body": row.body, "created_at": row.created_at}


def pull_data(pull, *, creation=False):
    return {
        **submission_data(pull),
        "state": "open" if creation else pull.lifecycle.state,
        "number": pull.number,
        "base": pull.base,
        "head": pull.head,
        "title": pull.title,
    }


def comment_data(comment):
    return {
        **submission_data(comment),
        "id": comment.pk,
        "base_oid": comment.base_oid,
        "head_oid": comment.head_oid,
    }


@endpoint("GET", "POST", post="can_push", atomic_read=True)
def pulls(request, repo):
    if request.method == "POST":
        data = fields(request, "title", "body", "base", "head", "request_id")
        return pull_data(reviews.submit(repo, request.principal, data), creation=True)
    if request.META.get("QUERY_STRING"):
        return Projection.parse(request, PULL_FIELDS).values(repo.pull_set, "number", PULL_FIELDS)
    return items(repo.pull_set.select_related("author", "lifecycle").order_by("-number"), pull_data)


@endpoint("GET", atomic_read=True)
def detail(request, repo, number):
    pull = reviews.get_pull(repo, number, lifecycle=True)
    comments = pull.comment_set.select_related("author").order_by("pk")
    result = {**pull_data(pull), "comments": items(comments, comment_data)["items"]}
    if pin := proposal_store.current(pull, require_ready=False):
        actor = request.principal
        ready = pin.ready
        comment = can_comment(actor, repo, pull)
        update = (
            ready
            and comment
            and pull.lifecycle.state == "open"
            and pull.author_id == actor.user.pk
            and eligible(actor, repo)
            and sources(repo, actor).filter(pk=pin.fork_id).exists()
        )
        result["fork"] = dict(
            branch=pin.branch,
            head_oid=pin.head_oid,
            ref=pin.ref,
            generation=pull.lifecycle.generation,
            ready=ready,
            can_comment=comment,
            can_update=update,
            source_id=pin.fork.target_id if update else None,
        )
    return result


@endpoint("GET")
def comparison(request, repo, number, view):
    actor = request.principal
    with read_snapshot():
        if actor.user:
            actor.revalidate()
        snapshot = authorized(actor, pk=repo.pk)
        pull = reviews.get_pull(snapshot, number)
        pin = proposal_store.current(pull)
    try:
        if view == "files":
            revision = reviews.pull_comparison(repo, pull)
            return {"revision": revision, "files": list(reviews.changes(repo, revision))}
        return reviews.patch(repo, pull, fields(request, "path", "base_oid", "head_oid"))
    finally:
        with read_snapshot():
            if actor.user:
                actor.revalidate()
            current = authorized(actor, pk=repo.pk)
            if current.visibility_version != snapshot.visibility_version:
                raise visibility_changed()
            if pin and proposal_store.current(pull) != pin:
                raise Problem(409, "revision_changed", "Refresh the comparison.")


@endpoint("POST", post=None)
def comments(request, repo, number):
    data = fields(request, "body", "base_oid", "head_oid", "request_id")
    return comment_data(reviews.submit(repo, request.principal, data, number))
