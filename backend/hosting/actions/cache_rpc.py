"""Cache service v2 for Actions jobs: Twirp JSON RPCs and signed archive transfers.

actions/cache v4 and later call `CacheService` at `/twirp/` on the origin of
`ACTIONS_RESULTS_URL` with the job's runtime token, then move the archive through the signed URL
a call returns: one Put Blob upload or one GET download. A save the client should log and not
retry (a taken key, a full budget, a job that may not write) answers `{ok: false, message}`.

Scopes: an entry belongs to the run's branch or tag, or to `refs/pull/<n>/merge` for a pull
request. A job reads its own scope, then the pull request's base branch, then the default branch.
It writes only its own scope, and only for events that do not act on untrusted input; a run with
no branch or tag reads the default branch and writes nothing. A run of an approved fork revision
reads and writes only its pull request's merge ref, which no trusted run uses.
"""

import os
import re

from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from ..errors import Problem, invalid
from ..models import CacheEntry
from . import artifact_rpc, cache_store, grants, sources
from . import twirp as rpc

SERVICE = "github.actions.results.api.v1.CacheService"
DOWNLOAD_TTL = cache_store.LEASE
_SIGNING_SALT = "hosting.actions.cache_rpc.archive"
# Comment, review, discussion, issue and workflow_run events act on untrusted input: read only.
WRITE_EVENTS = frozenset(
    ("push", "schedule", "workflow_dispatch", "repository_dispatch", "create", "release", "pull_request")
)
SCOPE_LIMIT = 255
_BRANCH_OR_TAG = re.compile(r"refs/(?:heads|tags)/[^\x00]+")
_MERGE = re.compile(r"refs/pull/[1-9][0-9]{0,18}/merge")


def scopes(job):
    """(scopes `job` reads, in lookup order; the scope it writes, or None)."""
    plan = job.plan or {}
    event = plan.get("event_name") or ""
    event_ref = str(plan.get("event_ref") or "")
    merge_ref = str(plan.get("merge_ref") or "")
    own = base = None
    if event == "pull_request":
        # A pull request's event ref is its base branch, which it reads but never writes.
        own = merge_ref if _MERGE.fullmatch(merge_ref) else None
        base = event_ref if event_ref.startswith("refs/heads/") else None
    elif _BRANCH_OR_TAG.fullmatch(event_ref):
        own = event_ref
    if plan.get("event_trust") == grants.UNTRUSTED_FORK:
        # Trusted branch caches can hold data a fork's code must not see. A fork pull request's
        # merge ref only ever holds its own approved runs' entries: branch pull requests and other
        # events never use it.
        reads = [own] if own and len(own) <= SCOPE_LIMIT else []
        return reads, (own if reads and event in WRITE_EVENTS else None)
    default_ref, _ = sources.default_branch_info(job.repo)
    reads = [scope for scope in dict.fromkeys((own, base, default_ref)) if scope and len(scope) <= SCOPE_LIMIT]
    write = own if own in reads and event in WRITE_EVENTS else None
    return reads, write


def _key_and_version(body):
    return cache_store.check_key(body.get("key")), cache_store.check_version(body.get("version"))


def get_download_url(request, grant, body):
    key, version = _key_and_version(body)
    restore_keys = body.get("restore_keys") or []
    if not isinstance(restore_keys, list) or len(restore_keys) + 1 > cache_store.MAX_KEYS:
        raise invalid(f"Give at most {cache_store.MAX_KEYS} keys including restore keys.")
    restore_keys = [cache_store.check_key(item) for item in restore_keys]
    reads, _ = scopes(grant.job)
    entry = cache_store.lookup(grant.job.repo_id, reads, key, restore_keys, version)
    if entry is None:
        return {"ok": False, "signed_download_url": "", "matched_key": ""}
    url = artifact_rpc.signed_url(
        request, entry.token, "r", timezone.now() + DOWNLOAD_TTL, route="cache", salt=_SIGNING_SALT
    )
    return {"ok": True, "signed_download_url": url, "matched_key": entry.key}


def create_entry(request, grant, body):
    key, version = _key_and_version(body)
    _, scope = scopes(grant.job)
    if scope is None:
        # actions/cache 6.1 (toolkit #2435) reports this prefix as a policy denial instead of a
        # key another job is creating.
        return {
            "ok": False,
            "signed_upload_url": "",
            "message": "cache write denied: this run may restore caches but not save them.",
        }
    try:
        entry = cache_store.create(grant.job, scope, key, version)
    except cache_store.Refused as err:
        return {"ok": False, "signed_upload_url": "", "message": str(err)}
    url = artifact_rpc.signed_url(request, entry.token, "w", entry.expires_at, route="cache", salt=_SIGNING_SALT)
    return {"ok": True, "signed_upload_url": url}


def finalize_entry(request, grant, body):
    key, version = _key_and_version(body)
    size = rpc.decimal(rpc.value(body, "size_bytes"), "size_bytes")
    entry = CacheEntry.objects.filter(job_id=grant.job_id, key=key, version=version, state="open").first()
    if entry is None:
        return {"ok": False, "entry_id": "0", "message": "This job has no open cache upload for this key and version."}
    entry = cache_store.finalize(entry, size)
    return {"ok": True, "entry_id": str(entry.pk)}


METHODS = {
    "GetCacheEntryDownloadURL": (get_download_url, "read"),
    "CreateCacheEntry": (create_entry, "write"),
    "FinalizeCacheEntryUpload": (finalize_entry, "write"),
}


@csrf_exempt
def twirp(request, method):
    return rpc.serve(request, SERVICE, method, METHODS, "cache")


# Archive transfers.


class _Archive:
    """Bytes [start, end) of an open archive descriptor, closed when the response closes."""

    def __init__(self, fd, start, end):
        self.fd, self.start, self.end = fd, start, end

    def __iter__(self):
        while self.start < self.end:
            chunk = os.pread(self.fd, min(cache_store.CHUNK, self.end - self.start), self.start)
            if not chunk:
                return
            self.start += len(chunk)
            yield chunk

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _upload(request, entry):
    if request.method != "PUT":
        raise Problem(405, "UnsupportedHttpVerb", "Cache upload URLs accept PUT only.")
    if request.GET.get("comp") is not None:
        raise Problem(400, "UnsupportedCacheUpload", "Upload a cache archive in one Put Blob request.")
    length = request.META.get("CONTENT_LENGTH") or ""
    if not re.fullmatch("[0-9]{1,10}", length):
        raise Problem(411, "MissingContentLengthHeader", "Send a Content-Length header.")
    cache_store.upload(entry, request, int(length))
    return HttpResponse(status=201)


def _download(request, entry):
    if request.method not in ("GET", "HEAD"):
        raise Problem(405, "UnsupportedHttpVerb", "Cache download URLs accept GET and HEAD only.")
    if entry.state != "finalized":
        raise Problem(404, "BlobNotFound", "The cache entry no longer exists.")
    fd = cache_store.open_archive(entry)
    archive = _Archive(fd, 0, 0)
    try:
        span = artifact_rpc.byte_range(request, entry.size)
    except Problem:
        archive.close()
        raise
    if span is None or request.method == "HEAD":
        archive.close()
        if span is None:
            return artifact_rpc.unsatisfiable(entry.size)
        response = HttpResponse(b"")
    else:
        archive.start, archive.end = span[0], span[1]
        response = StreamingHttpResponse(archive)
    return artifact_rpc.describe(response, span, entry.size, "application/octet-stream", entry.sha256)


@csrf_exempt
def archive(request, token):
    """Serve one signed cache transfer: the upload of an open entry or the download of a
    finalized one, whose digest is checked first."""
    try:
        direction = artifact_rpc.authorized(request, token, salt=_SIGNING_SALT)
        entry = CacheEntry.objects.filter(token=token).first()
        if entry is None:
            raise Problem(404, "BlobNotFound", "No cache entry has this URL.")
        return _upload(request, entry) if direction == "w" else _download(request, entry)
    except Problem as err:
        return artifact_rpc.blob_error(err.status, err.code, err.detail)
