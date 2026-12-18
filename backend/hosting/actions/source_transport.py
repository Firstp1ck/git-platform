"""Header-only private source grants and read-only snapshot transfers."""

import hashlib
import time

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .. import publication
from ..errors import GIT_LIMIT, Limit, Problem, Unavailable, invalid, missing
from ..git import HTTP_TIMEOUT
from . import git_compat, source_grants, source_snapshot


def _failure(error):
    response = Problem(error.status, error.code, "Source request refused.").response()
    if error.status == 401:
        response["WWW-Authenticate"] = 'Basic realm="Git Platform Actions"'
    return response


def _validate(request, number, method, query="", *, allow_body=False):
    if (
        number > source_grants.MAX_ID
        or request.method != method
        or request.META.get("QUERY_STRING", "") != query
    ):
        raise missing()
    if not allow_body and (
        request.headers.get("Content-Length", "") not in ("", "0")
        or "Transfer-Encoding" in request.headers
    ):
        raise invalid()


@csrf_exempt
def issue(request, source_repo, source_commit):
    try:
        repo_id = int(source_repo)
        _validate(request, repo_id, "POST")
        return JsonResponse(source_grants.issue(request, repo_id, source_commit))
    except Problem as error:
        return _failure(error)


issue.methods = ("POST",)


def _archive(path, deadline):
    data = source_snapshot.archive(path, deadline=deadline)
    response = HttpResponse(data, content_type="application/zip")
    response["Content-Length"] = str(len(data))
    response["Content-Disposition"] = 'attachment; filename="snapshot.zip"'
    response["X-Content-SHA256"] = hashlib.sha256(data).hexdigest()
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _transfer(request, approval_id, endpoint):
    discovery = endpoint == "info/refs"
    upload = endpoint == "git-upload-pack"
    if upload:
        _validate(request, approval_id, "POST", allow_body=True)
        if request.headers.get("Content-Type") != "application/x-git-upload-pack-request":
            raise invalid()
    else:
        _validate(request, approval_id, "GET", "service=git-upload-pack" if discovery else "")
    if endpoint != "archive" and (
        request.headers.get("Git-Protocol") not in (None, "version=1", "version=2")
        or request.headers.get("Content-Encoding") not in (None, "gzip")
    ):
        raise invalid()

    deadline = time.monotonic() + HTTP_TIMEOUT
    agreement = source_grants.authorize(request, approval_id)
    body = b""
    if upload:
        body = request.body
        if not body:
            raise invalid()
        if len(body) > GIT_LIMIT:
            raise Limit()
        agreement = source_grants.authorize(request, approval_id)

    repo = agreement.source_repo
    with (
        publication.locked(repo, deadline=deadline),
        source_snapshot.snapshot(repo, agreement.source_commit, deadline=deadline) as path,
    ):
        if endpoint == "archive":
            response = _archive(path, deadline)
        else:
            result = git_compat.upload_pack(request, path, endpoint, body, deadline=deadline)
            response = git_compat.upload_response(result, discovery)
    source_grants.authorize(request, approval_id)
    return response


@csrf_exempt
def transfer(request, approval_id, endpoint):
    try:
        return _transfer(request, int(approval_id), endpoint.removeprefix("snapshot.git/"))
    except Problem as error:
        return _failure(error)
    except OSError:
        return _failure(Unavailable("Source transfer"))


transfer.methods = ("GET", "POST")
