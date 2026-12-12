import json
import re
from functools import wraps
from urllib.parse import parse_qsl

from django.contrib.auth import authenticate, login, logout
from django.db import transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_exempt, csrf_protect

from . import reviews
from .access import SLUG, authorized, role, token_user, visible
from .browse import branches, browse
from .errors import JSON_LIMIT, LIST_LIMIT, Limit, Problem, bounded, invalid, missing
from .git import initialize
from .models import Repository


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
        if request.content_type != "application/json":
            raise invalid("Expected a JSON object.")
        if len(request.body) > JSON_LIMIT:
            raise Limit()
        try:
            values = json.loads(request.body.decode("utf-8"), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise invalid() from None
    if not isinstance(values, dict) or set(values) != set(keys):
        raise invalid()
    for value in values.values():
        if not isinstance(value, str) or "\0" in value or re.search(r"[\ud800-\udfff]", value):
            raise invalid()
    return values


def endpoint(*methods, write_on_post=False, atomic_post=False):
    def decorate(view):
        @wraps(view)
        def dispatch(request, **params):
            if atomic_post and request.method == "POST":
                with transaction.atomic():
                    return respond(request, params)
            return respond(request, params)

        def respond(request, params):
            if request.method not in methods:
                raise missing()
            if "pk" in params:
                write = request.method == "POST" and write_on_post
                params["repo"] = authorized(request.user, write=write, pk=int(params.pop("pk")))
            if "number" in params:
                params["number"] = int(params["number"])
            return JsonResponse(view(request, **params))

        protected = csrf_protect(dispatch)

        @csrf_exempt
        @wraps(view)
        def authenticate_request(request, **params):
            if "Authorization" in request.headers:
                request.user = token_user(request, "Bearer")
                return dispatch(request, **params)
            if not request.user.is_authenticated:
                raise Problem(401, "auth_required", "Sign in to continue.")
            return protected(request, **params)

        return authenticate_request

    return decorate


def session(request, action):
    if action == "session" and request.method == "GET":
        if "Authorization" in request.headers:
            request.user = token_user(request, "Bearer")
    elif action == "login" and request.method == "POST":
        data = fields(request, "username", "password")
        user = authenticate(request, **data)
        if not user:
            raise Problem(401, "invalid_credentials", "Invalid credentials.")
        login(request, user)
    elif action == "logout" and request.method == "POST":
        if not request.user.is_authenticated:
            raise Problem(401, "auth_required", "Sign in to continue.")
        fields(request)
        logout(request)
    else:
        raise missing()
    return JsonResponse(
        {
            "user": request.user.username if request.user.is_authenticated else None,
            "csrf": get_token(request),
        }
    )


def repo_data(request, repo):
    owner = repo.owner.username
    return {
        "id": repo.pk,
        "owner": owner,
        "name": repo.name,
        "role": role(request.user, repo),
        "clone_url": request.build_absolute_uri(f"/git/{owner}/{repo.name}.git"),
    }


def items(query, serializer):
    return {"items": [serializer(row) for row in bounded(list(query[: LIST_LIMIT + 1]))]}


@endpoint("GET", "POST")
def repos(request):
    if request.method == "GET":
        return items(visible(request.user).order_by("pk"), lambda repo: repo_data(request, repo))
    name = fields(request, "name")["name"]
    if not re.fullmatch(SLUG, name):
        raise invalid("Use a lowercase repository slug of 1–64 characters.")
    repo, _ = Repository.objects.get_or_create(owner=request.user, name=name)
    if repo.ready:
        raise Problem(409, "repo_exists", "You already own a repository with this name.")
    initialize(repo)
    if not Repository.objects.filter(pk=repo.pk, ready=False).update(ready=True):
        raise Problem(409, "repo_exists", "You already own a repository with this name.")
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


def pull_data(pull):
    return {
        **submission_data(pull),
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


@endpoint("GET", "POST", write_on_post=True)
def pulls(request, repo):
    if request.method == "POST":
        data = fields(request, "title", "body", "base", "head", "request_id")
        return pull_data(reviews.submit(repo, request.user, data))
    return items(repo.pull_set.select_related("author").order_by("-number"), pull_data)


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
    return comment_data(reviews.submit(repo, request.user, data, number))
