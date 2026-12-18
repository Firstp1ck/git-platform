"""Artifact v4 service for Actions jobs: Twirp JSON RPCs and signed blob transfers.

upload-artifact v4 and download-artifact v5 call `ArtifactService` at `/twirp/` on the origin
of `ACTIONS_RESULTS_URL` (the client resolves an absolute path, dropping any prefix) with the
job's runtime token, then move bytes through the signed URLs those calls return, using
the Azure block blob subset that `@azure/storage-blob` sends. Every RPC authenticates the runtime
grant and must name that grant's own run and job IDs; only `GetSignedArtifactURL` names a
producer, which must be one the caller may read.

Reading rule: a job reads finished artifacts of its own attempt from itself (its own row, not
its matrix siblings) and from every row of the jobs it needs, directly, transitively or through an enclosing reusable-workflow call, including rows a
rerun reused from an earlier attempt with the same visibility and mode generations; bytes made
before an audience change stay with the audience they were made for. A later attempt's artifact shadows an earlier one of the
same name. Other runs' artifacts are read through the REST API (see `artifact_access`).

Blob URLs carry `sp` (direction), `se` (expiry), `rg` (the grant that obtained the URL) and an
HMAC over them and the upload token, so a download URL cannot upload, an expired URL is refused
and a URL cannot be moved to another grant. Each transfer repeats the grant's live checks
(cancellation, revocation, authority) and rechecks the upload or artifact against the read rule.
A successful GET of another job's artifact records the read once (`ActionArtifactDependency`), so
a partial rerun that keeps the producer can refuse when that input is gone.
"""

import re
from datetime import timedelta
from urllib.parse import quote
from xml.sax.saxutils import escape

from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.csrf import csrf_exempt

from .. import artifact_store
from ..errors import JSON_LIMIT, Problem, Unavailable, invalid
from ..models import (
    ActionArtifactDependency,
    ActionAttemptGraph,
    ActionJob,
    ArtifactReservation,
    RunArtifact,
)
from . import artifact_access, grants
from . import twirp as rpc
from .graph import graph_calls

SERVICE = "github.actions.results.api.v1.ArtifactService"
DOWNLOAD_TTL = timedelta(minutes=10)
_SIGNING_SALT = "hosting.actions.artifact_rpc.blob"
_HASH = re.compile("sha256:([0-9a-f]{64})")
_BLOCK_ENTRY = re.compile(r"<(Latest|Uncommitted|Committed)>([^<]{1,128})</\1>")
_RANGE = re.compile(r"bytes=(?:([0-9]{1,10})-([0-9]{0,10})|-([0-9]{1,10}))")

def _own_ids(job):
    return str(job.attempt.run_id), str(job.pk)


def _require_own(grant, body):
    run_id, job_id = _own_ids(grant.job)
    if body.get("workflow_run_backend_id") != run_id or body.get("workflow_job_run_backend_id") != job_id:
        raise Problem(403, "artifact_foreign_ids", "Use the run and job IDs of this job's runtime token.")


def _name(body):
    name = rpc.value(body, "name")
    if not isinstance(name, str):
        raise invalid("Name the artifact.")
    return name


def _signature(token, direction, expires, salt, grant_id=None):
    message = f"{token}:{direction}:{expires}" + ("" if grant_id is None else f":{grant_id}")
    return salted_hmac(salt, message, algorithm="sha256").hexdigest()


def signed_url(request, token, direction, expires_at, *, route="blob", salt=_SIGNING_SALT, grant=None):
    """A transfer URL under `/_actions/runtime/<route>/` bound to `direction`, `expires_at` and,
    when given, the `grant` whose live checks every transfer repeats."""
    expires = int(expires_at.timestamp())
    grant_id = None if grant is None else grant.pk
    bound = "" if grant_id is None else f"&rg={grant_id}"
    query = f"sp={direction}&se={expires}{bound}&sig={_signature(token, direction, expires, salt, grant_id)}"
    return request.build_absolute_uri(f"/_actions/runtime/{route}/{token}?{query}")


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
        .filter(
            reservation__job_id__in=readable_jobs(job),
            purged=False,
            expires_at__gt=timezone.now(),
            **artifact_access.same_audience(job.attempt),
        )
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
    """Reserve an upload. Version 4 uploads a zip archive. Version 7 (upload-artifact v7) also
    uploads one file unzipped, declaring the file's media type, which downloads then serve so
    download-artifact v8 knows not to unzip it."""
    _require_own(grant, body)
    version = body.get("version")
    if type(version) is not int or version not in (4, 7):
        raise invalid("Only artifact versions 4 and 7 are supported.")
    content_type = rpc.value(body, "mime_type")
    if content_type in (None, ""):
        content_type = artifact_store.ZIP_TYPE
    elif not isinstance(content_type, str):
        raise invalid("Give mime_type as a string.")
    else:
        content_type = content_type.lower()
    if content_type in artifact_store.ZIP_TYPES:
        content_type = artifact_store.ZIP_TYPE
    if version == 4 and content_type != artifact_store.ZIP_TYPE:
        raise invalid("Artifact version 4 uploads zip archives only.")
    # The request carries no size, so the upload holds the whole per-file limit until it finishes.
    reservation = artifact_store.reserve(
        grant.job, _name(body), artifact_store.FILE_LIMIT, content_type=content_type
    )
    url = signed_url(request, reservation.token, "w", reservation.expires_at, grant=grant)
    return {"ok": True, "signed_upload_url": url}


def finalize_artifact(request, grant, body):
    _require_own(grant, body)
    name = _name(body)
    size = rpc.decimal(rpc.value(body, "size"), "size")
    digest = rpc.value(body, "hash")
    match = _HASH.fullmatch(digest) if isinstance(digest, str) else None
    if match is None:
        raise invalid("Give the hash as sha256:<lower-case hex>.")
    reservation = ArtifactReservation.objects.filter(job_id=grant.job_id, name=name, state="open").first()
    if reservation is None:
        raise Problem(404, "artifact_not_found", "This job has no open upload with this name.")
    # Every type the downloader extracts is verified as an archive, whatever wrote the row.
    archive = reservation.content_type in artifact_store.ZIP_TYPES
    row = artifact_store.finalize(reservation, size=size, sha256=match.group(1), archive=archive)
    return {"ok": True, "artifact_id": str(row.pk)}


def list_artifacts(request, grant, body):
    _require_own(grant, body)
    name = rpc.value(body, "name_filter")
    wanted_id = rpc.value(body, "id_filter")
    if wanted_id is not None:
        wanted_id = rpc.decimal(wanted_id, "id_filter")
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
            return {"signed_url": signed_url(request, row.reservation.token, "r", expires_at, grant=grant)}
    raise Problem(404, "artifact_not_found", "No artifact with this name is readable by this job.")


def delete_artifact(request, grant, body):
    _require_own(grant, body)
    row = artifact_store.delete(grant.job, _name(body))
    return {"ok": True, "artifact_id": str(row.pk)}


METHODS = {
    "CreateArtifact": (create_artifact, "write"),
    "FinalizeArtifact": (finalize_artifact, "write"),
    "ListArtifacts": (list_artifacts, "read"),
    "GetSignedArtifactURL": (get_signed_artifact_url, "read"),
    "DeleteArtifact": (delete_artifact, "write"),
}


@csrf_exempt
def twirp(request, method):
    return rpc.serve(request, SERVICE, method, METHODS, "artifacts")


# Blob transfers.


def blob_error(status, code, message):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f"<Error><Code>{escape(code)}</Code><Message>{escape(message)}</Message></Error>"
    )
    response = HttpResponse(body, status=status, content_type="application/xml")
    response["x-ms-error-code"] = code
    return response


def authorized(request, token, *, salt=_SIGNING_SALT, bound=False):
    """The direction a signed transfer URL grants, or (direction, grant ID) when `bound`; raises
    403 for a bad or expired signature, or an unbound URL where a bound one is required."""
    direction, expires, signature = (request.GET.get(key, "") for key in ("sp", "se", "sig"))
    grant_id = request.GET.get("rg")
    if (
        direction not in ("r", "w")
        or not re.fullmatch("[0-9]{1,12}", expires)
        or not re.fullmatch("[0-9a-f]{64}", signature)
        or (grant_id is not None and not re.fullmatch("[1-9][0-9]{0,18}", grant_id))
        or (bound and grant_id is None)
        or not constant_time_compare(signature, _signature(token, direction, int(expires), salt, grant_id))
    ):
        raise Problem(403, "AuthenticationFailed", "The signature is not valid for this blob.")
    if int(expires) <= timezone.now().timestamp():
        raise Problem(403, "AuthenticationFailed", "The signed URL has expired.")
    return (direction, int(grant_id)) if bound else direction


def _transfer_grant(grant_id):
    """The live grant a bound URL names, or 403 in the blob error vocabulary."""
    try:
        return grants.live_grant(grant_id)
    except Problem:
        raise Problem(403, "AuthenticationFailed", "The job that obtained this URL is no longer authorized.") from None


def _may_read(grant, row):
    """Whether `grant` may still read artifact `row`: through the runtime service, the rule of
    `readable_jobs`; through the REST API, the cross-run rule of `artifact_access`."""
    if grant.kind == "runtime":
        return any(candidate.pk == row.pk for candidate in _readable(grant.job))
    if grant.kind == "api_git" and grants.scope_allows(grant.scopes, "actions", "read"):
        return artifact_access.cross_run_readable(grant, row)
    return False


def _payload(request, limit):
    length = request.META.get("CONTENT_LENGTH") or ""
    if not re.fullmatch("[0-9]{1,10}", length):
        raise Problem(411, "MissingContentLengthHeader", "Send a Content-Length header.")
    if int(length) > limit:
        raise Problem(413, "RequestBodyTooLarge", f"The body exceeds {limit} bytes.")
    return request.body


def _upload(request, reservation, grant):
    if grant.kind != "runtime" or grant.job_id != reservation.job_id:
        raise Problem(403, "AuthenticationFailed", "This URL was not issued to the uploading job.")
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


def _download(request, reservation, grant_id):
    if request.method not in ("GET", "HEAD"):
        raise Problem(405, "UnsupportedHttpVerb", "Download URLs accept GET and HEAD only.")

    def current():
        grant = _transfer_grant(grant_id)
        row = (
            RunArtifact.objects.select_related("reservation__job__attempt")
            .filter(reservation=reservation, purged=False, expires_at__gt=timezone.now())
            .first()
        )
        if row is None or not _may_read(grant, row):
            raise Problem(404, "BlobNotFound", "The artifact no longer exists or is no longer readable.")
        return grant, row

    data = artifact_store.content(current()[1])
    # Cancellation, revocation, deletion or expiry while the bytes were read refuses the transfer.
    grant, row = current()
    span = byte_range(request, len(data))
    if span is None:
        return unsatisfiable(len(data))
    if request.method == "GET":
        record_dependency(grant, row)
    response = HttpResponse(data[span[0] : span[1]] if request.method == "GET" else b"")
    content_type = row.reservation.content_type
    filename = row.filename + ".zip" if content_type in artifact_store.ZIP_TYPES else row.filename
    return describe(response, span, len(data), content_type, row.sha256, filename=filename)


def record_dependency(grant, row):
    """Record that the runtime job of `grant` read `row`, another job's artifact of its own run,
    so a partial rerun that keeps the producer can check the input is still there. Idempotent.
    Raises 503 when the record cannot be written, and the bytes are then not sent."""
    if grant.kind != "runtime" or row.reservation is None:
        return
    producer = row.reservation.job
    if producer.pk == grant.job_id or producer.attempt.run_id != grant.job.attempt.run_id:
        return
    existing = ActionArtifactDependency.objects.filter(consumer_id=grant.job_id, artifact_id=row.pk)
    if existing.exists():
        return
    try:
        with transaction.atomic():
            ActionArtifactDependency.objects.create(consumer_id=grant.job_id, artifact_id=row.pk)
    except IntegrityError:
        # A concurrent read of the same artifact may have recorded it first; anything else (the
        # job stopped or the artifact was purged since the check) refuses the transfer.
        if not existing.exists():
            raise Unavailable("Recording the artifact read") from None


def byte_range(request, size):
    """(start, end, ranged) for the bytes a GET or HEAD asks for: one Range, or the whole blob
    without one. Returns None when the range is not satisfiable; raises 400 for any other form."""
    requested = request.headers.get("Range")
    if not requested:
        return 0, size, False
    match = _RANGE.fullmatch(requested.strip())
    if match is None:
        raise invalid("Request one byte range.")
    if match.group(3) is not None:
        # A suffix range names the last N bytes, all of them when N exceeds the size.
        start, end = max(size - int(match.group(3)), 0), size
        if int(match.group(3)) == 0:
            start = size
    else:
        start = int(match.group(1))
        end = min(int(match.group(2)) + 1, size) if match.group(2) else size
    return None if start >= size or end <= start else (start, end, True)


def unsatisfiable(size):
    response = blob_error(416, "InvalidRange", "The range is not satisfiable.")
    response["Content-Range"] = f"bytes */{size}"
    return response


def attachment(filename):
    """A Content-Disposition naming `filename`. download-artifact v8 saves a raw artifact under
    the `filename*` name; the plain `filename` is an ASCII stand-in for other clients."""
    fallback = "".join(c if " " <= c <= "~" and c not in "\"';%\\" else "_" for c in filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def describe(response, span, size, content_type, sha256, *, filename=None):
    """Set the status and blob headers of a download of `span` (from `byte_range`) of `size` bytes.

    A signed URL is on the platform origin and the job chose the bytes and the media type, so a
    browser that opens one gets a sandboxed download, never a page.
    """
    start, end, ranged = span
    response.status_code = 206 if ranged else 200
    response["Content-Type"] = content_type
    response["Content-Disposition"] = attachment(filename) if filename else "attachment"
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Length"] = str(end - start)
    response["Accept-Ranges"] = "bytes"
    response["ETag"] = f'"{sha256}"'
    response["x-ms-blob-type"] = "BlockBlob"
    if ranged:
        response["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    return response


@csrf_exempt
def blob(request, token):
    """Serve one signed blob transfer: uploads to an open upload, downloads of a live artifact."""
    try:
        direction, grant_id = authorized(request, token, bound=True)
        reservation = ArtifactReservation.objects.filter(token=token).first()
        if reservation is None:
            raise Problem(404, "BlobNotFound", "No upload or artifact has this URL.")
        if direction == "w":
            return _upload(request, reservation, _transfer_grant(grant_id))
        return _download(request, reservation, grant_id)
    except Problem as err:
        return blob_error(err.status, err.code, err.detail)
