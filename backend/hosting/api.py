import json
import re
from dataclasses import asdict
from functools import wraps
from urllib.parse import parse_qsl

from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt, csrf_protect

from . import reviews
from .access import SLUG, auth_required, authorized, forbidden, permissions, principal, repositories
from .browse import branches, browse
from .errors import JSON_LIMIT, LIST_LIMIT, Limit, Problem, bounded, invalid, missing
from .git import initialize
from .models import Alias, Repository

PAGE_SIZE = 50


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
):
    def decorate(view):
        @wraps(view)
        def dispatch(request, **params):
            if request.method not in methods:
                raise missing()
            if (atomic_post and request.method == "POST") or (
                atomic_read and request.method == "GET"
            ):
                with transaction.atomic():
                    if request.principal.user is not None:
                        request.principal.revalidate()
                    result = respond(request, params)
            else:
                result = respond(request, params)
            return result if isinstance(result, HttpResponse) else JsonResponse(result)

        def respond(request, params):
            if "pk" in params:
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
            public_read = "pk" in params and request.method == "GET" and not admin and not member
            if actor.user is None and not (anonymous or public_read):
                raise auth_required()
            return protected(request, **params)

        return authenticate_request

    return decorate


def repo_data(request, repo):
    owner = repo.owner.username
    return {
        "id": repo.pk,
        "owner": owner,
        "name": repo.name,
        "visibility": repo.visibility,
        **asdict(permissions(request.principal, repo)),
        "clone_url": request.build_absolute_uri(f"/git/{owner}/{repo.name}.git"),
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
        return items(
            repositories(request.principal).order_by("pk"), lambda repo: repo_data(request, repo)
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


@endpoint("GET", "POST", post="can_push")
def pulls(request, repo):
    if request.method == "POST":
        data = fields(request, "title", "body", "base", "head", "request_id")
        return pull_data(reviews.submit(repo, request.principal, data), creation=True)
    return items(repo.pull_set.select_related("author", "lifecycle").order_by("-number"), pull_data)


@endpoint("GET")
def detail(request, repo, number, view=None):
    pull = reviews.get_pull(repo, number)
    if view == "files":
        revision = reviews.comparison(repo, pull.base, pull.head)
        return {"revision": revision, "files": list(reviews.changes(repo, revision))}
    if view == "patch":
        return reviews.patch(repo, pull, fields(request, "path", "base_oid", "head_oid"))
    comments = pull.comment_set.select_related("author").order_by("pk")
    return {**pull_data(pull), "comments": items(comments, comment_data)["items"]}


@endpoint("POST")
def comments(request, repo, number):
    data = fields(request, "body", "base_oid", "head_oid", "request_id")
    return comment_data(reviews.submit(repo, request.principal, data, number))
