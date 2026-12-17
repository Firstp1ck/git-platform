"""Read-only Git LFS basic downloads for a single approved source snapshot."""

import json
import re
import time

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .. import publication
from ..api import string_fields, unique_fields
from ..errors import JSON_LIMIT, Limit, Problem, Unavailable, invalid
from ..git import HTTP_TIMEOUT, git
from . import source_grants, source_lfs, source_snapshot, source_transport

MEDIA = "application/vnd.git-lfs+json"
CONTENT_TYPE = re.compile(
    re.escape(MEDIA) + r'(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?', re.I | re.ASCII
)


def _objects(body, deadline):
    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise invalid() from None
    if not isinstance(payload, dict) or payload.keys() - {
        "operation",
        "objects",
        "hash_algo",
        "transfers",
        "ref",
    }:
        raise invalid()
    transfers = payload.get("transfers", ["basic"])
    objects = payload.get("objects")
    if (
        payload.get("operation") != "download"
        or payload.get("hash_algo", "sha256") != "sha256"
        or not isinstance(transfers, list)
        or "basic" not in transfers
        or not all(isinstance(t, str) and re.fullmatch(r"[a-zA-Z0-9._-]+", t) for t in transfers)
        or not isinstance(objects, list)
        or not 1 <= len(objects) <= 100
    ):
        raise invalid()
    for item in objects:
        if (
            not isinstance(item, dict)
            or item.keys() != {"oid", "size"}
            or not isinstance(item["oid"], str)
            or not re.fullmatch("[0-9a-f]{64}", item["oid"])
            or type(item["size"]) is not int
            or item["size"] < 0
        ):
            raise invalid()
    if "ref" in payload:
        name = string_fields(payload["ref"], ("name",))["name"]
        if (
            not name
            or len(name.encode()) > 4096
            or git("check-ref-format", "refs/" + name, missing_ok=True, deadline=deadline) is None
        ):
            raise invalid()
    return objects


def _batch(request, objects, allowed):
    prefix = request.build_absolute_uri(request.path.removesuffix("batch"))
    results = []
    for item in objects:
        oid = item["oid"]
        if allowed.get(oid) == item["size"]:
            results.append(dict(item, actions={"download": {"href": prefix + oid}}))
        else:
            results.append(dict(item, error={"code": 404, "message": "Object unavailable."}))
    return JsonResponse({"transfer": "basic", "objects": results}, content_type=MEDIA)


def _download(data, oid):
    response = HttpResponse(data, content_type="application/octet-stream")
    response["Content-Length"] = str(len(data))
    response["Content-Disposition"] = f'attachment; filename="{oid}"'
    response["X-Content-SHA256"] = oid
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _transfer(request, approval_id, target):
    batch = target == "batch"
    source_transport._validate(request, approval_id, "POST" if batch else "GET", allow_body=batch)
    deadline = time.monotonic() + HTTP_TIMEOUT
    agreement = source_grants.authorize(request, approval_id)
    if batch:
        if (
            not CONTENT_TYPE.fullmatch(request.headers.get("Content-Type", ""))
            or "Content-Encoding" in request.headers
            or "Transfer-Encoding" in request.headers
        ):
            raise invalid()
        if int(request.META.get("CONTENT_LENGTH") or 0) > JSON_LIMIT:
            raise Limit()
        body = request.body
        agreement = source_grants.authorize(request, approval_id)
        if len(body) > JSON_LIMIT:
            raise Limit()
        objects = _objects(body, deadline)

    repo = agreement.source_repo
    with (
        publication.locked(repo, deadline=deadline),
        source_snapshot.snapshot(repo, agreement.source_commit, deadline=deadline) as path,
    ):
        allowed = source_lfs.pointers(path, deadline=deadline)
        if batch:
            response = _batch(request, objects, allowed)
        else:
            data = source_lfs.read_object(repo, allowed, target, deadline=deadline)
            response = _download(data, target)
    source_grants.authorize(request, approval_id)
    return response


@csrf_exempt
def transfer(request, approval_id, target):
    try:
        return _transfer(request, int(approval_id), target)
    except Problem as error:
        return source_transport._failure(error)
    except OSError:
        return source_transport._failure(Unavailable("Source transfer"))


transfer.methods = ("GET", "POST")
