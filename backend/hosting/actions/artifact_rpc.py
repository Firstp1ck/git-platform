"""Artifact v4 service for Actions jobs: Twirp JSON RPCs and signed blob transfers.

upload-artifact v4 and download-artifact v5 call `ArtifactService` at `/twirp/` on the origin
of `ACTIONS_RESULTS_URL` (the client resolves an absolute path, dropping any prefix) with the
job's runtime token, then move bytes through the signed URLs those calls return, using
the Azure block blob subset that `@azure/storage-blob` sends. Every RPC authenticates the runtime
grant and must name that grant's own run and job IDs; only `GetSignedArtifactURL` names a
producer, which must be one the caller may read.

Reading rule: a job reads finished artifacts of its own attempt from itself (its own row, not
its matrix siblings) and from every row of the jobs it needs, directly, transitively or through an enclosing reusable-workflow call, including rows a
rerun reused from an earlier attempt. A later attempt's artifact shadows an earlier one of the
same name. Cross-run access stays closed until checklist item 34.

Blob URLs carry `sp` (direction), `se` (expiry) and an HMAC over both and the upload token, so
a download URL cannot upload and an expired URL is refused. Each transfer rechecks the upload or
artifact it names.
"""

import json
import re
from datetime import timedelta
from xml.sax.saxutils import escape

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.csrf import csrf_exempt

from .. import artifact_store
from ..errors import JSON_LIMIT, Problem, invalid
from ..models import ActionAttemptGraph, ActionJob, ArtifactReservation, RunArtifact
from . import grants
from .graph import graph_calls

SERVICE = "github.actions.results.api.v1.ArtifactService"
DOWNLOAD_TTL = timedelta(minutes=10)
_SIGNING_SALT = "hosting.actions.artifact_rpc.blob"
_HASH = re.compile("sha256:([0-9a-f]{64})")
_BLOCK_ENTRY = re.compile(r"<(Latest|Uncommitted|Committed)>([^<]{1,128})</\1>")
_RANGE = re.compile(r"bytes=(?:([0-9]{1,10})-([0-9]{0,10})|-([0-9]{1,10}))")

# Twirp error codes and their HTTP statuses (twirp spec v7).
_TWIRP_STATUS = {
    "invalid_argument": 400,
    "malformed": 400,
    "unauthenticated": 401,
    "permission_denied": 403,
    "bad_route": 404,
    "not_found": 404,
    "already_exists": 409,
    "failed_precondition": 412,
    "resource_exhausted": 429,
    "internal": 500,
    "unimplemented": 501,
    "unavailable": 503,
}


def _twirp_error(code, msg, reason=None):
    body = {"code": code, "msg": msg}
    if reason:
        body["meta"] = {"reason": reason}
    return JsonResponse(body, status=_TWIRP_STATUS[code])


def _twirp_code(problem):
    """The Twirp code for a store or grant Problem. Quota and closed uploads are not retried."""
    if problem.code in _TWIRP_STATUS:
        return problem.code
    if problem.status == 409:
        return "already_exists" if problem.code == "artifact_name_taken" else "failed_precondition"
    return {
        400: "invalid_argument",
        401: "unauthenticated",
        403: "permission_denied",
        404: "not_found",
        413: "invalid_argument",
        429: "resource_exhausted",
        503: "unavailable",
    }.get(problem.status, "internal")


def _body(request):
    if request.content_type != "application/json":
        raise Problem(400, "malformed", "Send the request as Twirp JSON.")
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise Problem(400, "malformed", "The request body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise Problem(400, "malformed", "The request body must be a JSON object.")
    return body


def _value(body, key):
    """A protojson field, unwrapping the `{"value": ...}` form of wrapper types."""
    value = body.get(key)
    if isinstance(value, dict) and set(value) == {"value"}:
        value = value["value"]
    return value


def _decimal(value, field):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch("0|[1-9][0-9]{0,18}", value):
        return int(value)
    raise invalid(f"Give {field} as a decimal number.")


def _own_ids(job):
    return str(job.attempt.run_id), str(job.pk)


def _require_own(grant, body):
    run_id, job_id = _own_ids(grant.job)
    if body.get("workflow_run_backend_id") != run_id or body.get("workflow_job_run_backend_id") != job_id:
        raise Problem(403, "artifact_foreign_ids", "Use the run and job IDs of this job's runtime token.")


def _name(body):
    name = _value(body, "name")
    if not isinstance(name, str):
        raise invalid("Name the artifact.")
    return name


def _signature(token, direction, expires):
    message = f"{token}:{direction}:{expires}"
    return salted_hmac(_SIGNING_SALT, message, algorithm="sha256").hexdigest()


def _signed_url(request, token, direction, expires_at):
    expires = int(expires_at.timestamp())
    query = f"sp={direction}&se={expires}&sig={_signature(token, direction, expires)}"
    return request.build_absolute_uri(f"/_actions/runtime/blob/{token}?{query}")


def readable_jobs(job):
    """Primary keys of the jobs whose artifacts `job` may read (see the module docstring)."""
    graph = ActionAttemptGraph.objects.filter(attempt_id=job.attempt_id).first()
    # Self-access names this row only: matrix cells share `job_id` but not their artifacts.
    keys, needed = {job.job_id}, set()
    if graph is not None:
        templates, calls = graph.templates, graph_calls(graph)
        pending = [job.job_id]
        while pending:
            key = pending.pop()
            parts = key.split("/")
            # A job inside a call also waits for everything the enclosing calls need.
            for node_key in ["/".join(parts[:end]) for end in range(len(parts), 0, -1)]:
                node = templates.get(node_key) or calls.get(node_key)
                for need in (node or {}).get("needs") or []:
                    members = [t for t in templates if t.startswith(f"{need}/")] if need in calls else [need]
                    for member in members:
                        if member not in keys:
                            keys.add(member)
                            needed.add(member)
                            pending.append(member)
    rows = ActionJob.objects.filter(attempt_id=job.attempt_id, job_id__in=needed).values_list("pk", "reused_from_id")
    return {job.pk} | {pk for row in rows for pk in row if pk is not None}


def _readable(job):
    """Live artifacts `job` may read, one per name, the latest attempt first."""
    rows = (
        RunArtifact.objects.select_related("reservation__job__attempt")
        .filter(reservation__job_id__in=readable_jobs(job), purged=False, expires_at__gt=timezone.now())
        .order_by("-reservation__job__attempt__attempt_number", "-pk")
    )
    seen, out = set(), []
    for row in rows:
        if row.filename not in seen:
            seen.add(row.filename)
            out.append(row)
    return out


def _listed(row):
    producer = row.reservation.job
    return {
        "workflow_run_backend_id": str(producer.attempt.run_id),
        "workflow_job_run_backend_id": str(producer.pk),
        "database_id": str(row.pk),
        "name": row.filename,
        "size": str(row.size),
        "created_at": row.reservation.closed_at.isoformat().replace("+00:00", "Z"),
        "digest": f"sha256:{row.sha256}",
    }


def create_artifact(request, grant, body):
    _require_own(grant, body)
    if body.get("version") != 4:
        raise invalid("Only artifact version 4 is supported.")
    if _value(body, "mime_type") not in (None, "", "application/zip"):
        raise invalid("Only zip artifacts are supported.")
    # The request carries no size, so the upload holds the whole per-file limit until it finishes.
    reservation = artifact_store.reserve(grant.job, _name(body), artifact_store.FILE_LIMIT)
    return {"ok": True, "signed_upload_url": _signed_url(request, reservation.token, "w", reservation.expires_at)}


def finalize_artifact(request, grant, body):
    _require_own(grant, body)
    name = _name(body)
    size = _decimal(_value(body, "size"), "size")
    digest = _value(body, "hash")
    match = _HASH.fullmatch(digest) if isinstance(digest, str) else None
    if match is None:
        raise invalid("Give the hash as sha256:<lower-case hex>.")
    reservation = ArtifactReservation.objects.filter(job_id=grant.job_id, name=name, state="open").first()
    if reservation is None:
        raise Problem(404, "artifact_not_found", "This job has no open upload with this name.")
    row = artifact_store.finalize(reservation, size=size, sha256=match.group(1), archive=True)
    return {"ok": True, "artifact_id": str(row.pk)}


def list_artifacts(request, grant, body):
    _require_own(grant, body)
    name = _value(body, "name_filter")
    wanted_id = _value(body, "id_filter")
    if wanted_id is not None:
        wanted_id = _decimal(wanted_id, "id_filter")
    rows = [
        row
        for row in _readable(grant.job)
        if (name is None or row.filename == name) and (wanted_id is None or row.pk == wanted_id)
    ]
    return {"artifacts": [_listed(row) for row in rows]}


def get_signed_artifact_url(request, grant, body):
    name = _name(body)
    run_id, job_id = body.get("workflow_run_backend_id"), body.get("workflow_job_run_backend_id")
    for row in _readable(grant.job):
        producer = row.reservation.job
        if row.filename == name and (str(producer.attempt.run_id), str(producer.pk)) == (run_id, job_id):
            expires_at = min(timezone.now() + DOWNLOAD_TTL, row.expires_at)
            return {"signed_url": _signed_url(request, row.reservation.token, "r", expires_at)}
    raise Problem(404, "artifact_not_found", "No artifact with this name is readable by this job.")


def delete_artifact(request, grant, body):
    _require_own(grant, body)
    row = artifact_store.delete(grant.job, _name(body))
    return {"ok": True, "artifact_id": str(row.pk)}


_METHODS = {
    "CreateArtifact": (create_artifact, "write"),
    "FinalizeArtifact": (finalize_artifact, "write"),
    "ListArtifacts": (list_artifacts, "read"),
    "GetSignedArtifactURL": (get_signed_artifact_url, "read"),
    "DeleteArtifact": (delete_artifact, "write"),
}


@csrf_exempt
def twirp(request, service, method):
    """Dispatch one Twirp JSON call. Unknown services and methods report `bad_route`."""
    handler = _METHODS.get(method) if service == SERVICE else None
    if handler is None or request.method != "POST":
        return _twirp_error("bad_route", f"No route for {request.method} {service}/{method}.")
    call, level = handler
    try:
        grant = grants.authenticate_grant(request, kind="runtime", required_scope="artifacts", required_level=level)
        return JsonResponse(call(request, grant, _body(request)))
    except Problem as err:
        return _twirp_error(_twirp_code(err), err.detail, err.code)


# Blob transfers.


def _blob_error(status, code, message):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f"<Error><Code>{escape(code)}</Code><Message>{escape(message)}</Message></Error>"
    )
    response = HttpResponse(body, status=status, content_type="application/xml")
    response["x-ms-error-code"] = code
    return response


def _authorized(request, token):
    direction, expires, signature = (request.GET.get(key, "") for key in ("sp", "se", "sig"))
    if (
        direction not in ("r", "w")
        or not re.fullmatch("[0-9]{1,12}", expires)
        or not re.fullmatch("[0-9a-f]{64}", signature)
        or not constant_time_compare(signature, _signature(token, direction, int(expires)))
    ):
        raise Problem(403, "AuthenticationFailed", "The signature is not valid for this blob.")
    if int(expires) <= timezone.now().timestamp():
        raise Problem(403, "AuthenticationFailed", "The signed URL has expired.")
    return direction


def _payload(request, limit):
    length = request.META.get("CONTENT_LENGTH") or ""
    if not re.fullmatch("[0-9]{1,10}", length):
        raise Problem(411, "MissingContentLengthHeader", "Send a Content-Length header.")
    if int(length) > limit:
        raise Problem(413, "RequestBodyTooLarge", f"The body exceeds {limit} bytes.")
    return request.body


def _upload(request, reservation):
    if request.method != "PUT":
        raise Problem(405, "UnsupportedHttpVerb", "Upload URLs accept PUT only.")
    comp = request.GET.get("comp")
    if comp == "block":
        artifact_store.stage_block(
            reservation, request.GET.get("blockid", ""), _payload(request, artifact_store.FILE_LIMIT)
        )
    elif comp == "blocklist":
        try:
            text = _payload(request, JSON_LIMIT).decode("utf-8")
        except UnicodeDecodeError:
            raise invalid("Send the block list as UTF-8 XML.") from None
        artifact_store.commit_blocks(reservation, [match.group(2) for match in _BLOCK_ENTRY.finditer(text)])
    elif comp is None:
        artifact_store.stage_block(reservation, None, _payload(request, artifact_store.FILE_LIMIT))
    else:
        raise invalid(f"Unsupported blob operation {comp!r}.")
    return HttpResponse(status=201)


def _download(request, reservation):
    if request.method not in ("GET", "HEAD"):
        raise Problem(405, "UnsupportedHttpVerb", "Download URLs accept GET and HEAD only.")
    row = RunArtifact.objects.filter(reservation=reservation, purged=False, expires_at__gt=timezone.now()).first()
    if row is None:
        raise Problem(404, "BlobNotFound", "The artifact no longer exists.")
    data = artifact_store.content(row)
    status, start, end = 200, 0, len(data)
    requested = request.headers.get("Range")
    if requested:
        match = _RANGE.fullmatch(requested.strip())
        if match is None:
            raise invalid("Request one byte range.")
        if match.group(3) is not None:
            # A suffix range names the last N bytes, all of them when N exceeds the size.
            start, end = max(len(data) - int(match.group(3)), 0), len(data)
            if int(match.group(3)) == 0:
                start = len(data)
        else:
            start = int(match.group(1))
            end = min(int(match.group(2)) + 1, len(data)) if match.group(2) else len(data)
        if start >= len(data) or end <= start:
            response = _blob_error(416, "InvalidRange", "The range is not satisfiable.")
            response["Content-Range"] = f"bytes */{len(data)}"
            return response
        status = 206
    response = HttpResponse(data[start:end] if request.method == "GET" else b"", status=status)
    response["Content-Type"] = "application/zip"
    response["Content-Length"] = str(end - start)
    response["Accept-Ranges"] = "bytes"
    response["ETag"] = f'"{row.sha256}"'
    response["x-ms-blob-type"] = "BlockBlob"
    if status == 206:
        response["Content-Range"] = f"bytes {start}-{end - 1}/{len(data)}"
    return response


@csrf_exempt
def blob(request, token):
    """Serve one signed blob transfer: uploads to an open upload, downloads of a live artifact."""
    try:
        direction = _authorized(request, token)
        reservation = ArtifactReservation.objects.filter(token=token).first()
        if reservation is None:
            raise Problem(404, "BlobNotFound", "No upload or artifact has this URL.")
        return _upload(request, reservation) if direction == "w" else _download(request, reservation)
    except Problem as err:
        return _blob_error(err.status, err.code, err.detail)
