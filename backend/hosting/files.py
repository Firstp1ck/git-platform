"""Validate bounded binary transfers and keep file content out of metadata queries."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass

from django.db.models import Count, Q, Sum
from django.http import HttpResponse

from .api import string_fields, unique_fields
from .collaboration import ID, make_submission
from .errors import Limit, Problem, Unavailable, invalid
from .models import FileContent, StoredFile

UPLOAD_LIMIT = 16 * 1024**2
REPOSITORY_BYTES = 1024**3
REPOSITORY_FILES = 4096
CONTRIBUTOR_BYTES = 128 * 1024**2
UPLOAD_PATH = re.compile(
    rf"/api/v1/repos/{ID}/(?:(?:issues|pulls)/{ID}/attachments|releases/{ID}/assets|packages|spaces/[a-f0-9]{{32}}/files)"
)
OCTETS = "application/octet-stream"


def binary_post(request):
    return (
        request.method == "POST"
        and request.headers.get("Content-Type") == OCTETS
        and UPLOAD_PATH.fullmatch(request.path_info)
    )


def length(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        raise invalid()
    if len(value) > len(str(UPLOAD_LIMIT)) or int(value) > UPLOAD_LIMIT:
        raise Limit()
    return int(value)


def mismatch():
    return Problem(400, "digest_mismatch", "Check the file size and checksum.")


FILENAME_RULE = "Choose a filename of up to 120 letters, digits, spaces, dots, underscores or hyphens."


def valid_filename(name):
    """Whether `name` may name a stored file: it starts with an ASCII letter or digit, holds at
    most 120 letters, digits, spaces, dots, underscores or hyphens, and does not end with a space
    or dot. The file_metadata trigger enforces the same rule."""
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,119}", name)) and not name.endswith((" ", "."))


def metadata(request, *keys):
    if (
        not binary_post(request)
        or "Content-Encoding" in request.headers
        or request.META.get("QUERY_STRING")
    ):
        raise invalid()
    header = request.headers.get("X-Upload-Metadata", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,4096}", header):
        raise invalid()
    try:
        raw = base64.urlsafe_b64decode(header + "=" * (-len(header) % 4))
        if base64.urlsafe_b64encode(raw).rstrip(b"=") != header.encode():
            raise invalid()
        values = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise invalid() from None
    data = string_fields(values, ("request_id", "filename", "size", "sha256", *keys))
    if not valid_filename(data["filename"]):
        raise invalid(FILENAME_RULE)
    if not re.fullmatch(r"[a-f0-9]{64}", data["sha256"]):
        raise invalid()
    # HTTP allows leading zeros. The upload metadata size stays canonical.
    transport_length = (request.META.get("CONTENT_LENGTH") or "").lstrip("0")
    if length(data["size"]) != length(transport_length):
        raise mismatch()
    return make_submission(request, data)


def media(body):
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if body.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if body.startswith(b"\x1aE\xdf\xa3"):
        return "webm"
    if body[4:8] == b"ftyp":
        return "mp4"
    return "other"


@dataclass(frozen=True)
class Upload:
    filename: str
    sha256: str
    body: bytes


def receive(request, data):
    # Waitress provides a terminated stream after decoding chunks. Django's
    # LimitedStream would mask an overrun if CONTENT_LENGTH was understated.
    stream = request.META["wsgi.input"] if request.META.get("wsgi.input_terminated") else request
    body = stream.read(UPLOAD_LIMIT + 1)
    if len(body) > UPLOAD_LIMIT:
        raise Limit()
    if len(body) != int(data["size"]) or hashlib.sha256(body).hexdigest() != data["sha256"]:
        raise mismatch()
    return Upload(data["filename"], data["sha256"], body)


def store(repo, author, upload, target, **parents):
    """Call under BEGIN IMMEDIATE after checking the receipt and parent chain."""
    discussion = target not in ("asset", "package")
    active = StoredFile.objects.filter(repo=repo, removed_at=None)
    usage = active.aggregate(count=Count("id"), total=Sum("size", default=0))
    size = len(upload.body)
    if usage["count"] >= REPOSITORY_FILES or usage["total"] + size > REPOSITORY_BYTES:
        raise Limit()
    if discussion:
        mine = active.filter(Q(issue__isnull=False) | Q(pull__isnull=False), author=author)
        if mine.aggregate(total=Sum("size", default=0))["total"] + size > CONTRIBUTOR_BYTES:
            raise Limit()
    row = StoredFile.objects.create(
        repo=repo,
        author=author,
        filename=upload.filename,
        size=size,
        sha256=upload.sha256,
        media=media(upload.body),
        target=target,
        **parents,
    )
    FileContent.objects.create(file=row, data=upload.body)
    return row


def file_data(row):
    return {
        "id": row.pk,
        "filename": row.filename,
        "size": row.size,
        "sha256": row.sha256,
        "media": row.media,
        "author": row.author.username,
        "created_at": row.created_at,
        "removed_at": row.removed_at,
    }


def active_file(row):
    if row.removed_at is not None:
        raise Problem(410, "file_removed", "An operator withdrew this file.")


def verified_content(row):
    active_file(row)
    body = FileContent.objects.filter(file=row).values_list("data", flat=True).first()
    return attachment(row, body)


def attachment(row, body, *, filename=None):
    if (
        not isinstance(body, bytes)
        or len(body) != row.size
        or hashlib.sha256(body).hexdigest() != row.sha256
    ):
        raise Unavailable("File verification")
    if filename is None:
        filename = row.filename
    return HttpResponse(
        body,
        content_type=OCTETS,
        headers={
            "Content-Length": str(row.size),
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-SHA256": row.sha256,
            "X-Content-Type-Options": "nosniff",
        },
    )
