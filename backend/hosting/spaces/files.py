from django.db.models import Sum
from django.utils import timezone

from .. import files
from ..api import endpoint, fields, read_snapshot
from ..collaboration import replay, submission
from ..errors import LIST_LIMIT, Limit, bounded, missing
from .access import audit, check_version, current, number, receipt, write


def metadata(row):
    return dict(
        id=row.number,
        filename=row.filename,
        size=row.size,
        sha256=row.sha256,
        author=row.author.username,
        created_at=row.created_at,
        removed_at=row.removed_at,
    )


def lookup(space, file_id, *, content=False):
    rows = space.spacefile_set.select_related("author")
    if not content:
        rows = rows.defer("content")
    row = rows.filter(number=file_id).first()
    if not row:
        raise missing()
    return row


def store(space, user, name, sha256, body):
    rows = space.spacefile_set
    size = len(body)
    if (
        rows.count() >= LIST_LIMIT
        or rows.filter(removed_at=None).aggregate(total=Sum("size", default=0))["total"] + size
        > files.CONTRIBUTOR_BYTES
    ):
        raise Limit()
    return rows.create(
        number=number(rows), author=user, filename=name, size=size, sha256=sha256, content=body
    )


@endpoint("GET", "POST", post=None)
def collection(request, repo, name):
    actor = request.principal
    if request.method == "GET":
        fields(request)
        with read_snapshot():
            space = current(actor, repo, name)
            rows = space.spacefile_set.select_related("author").defer("content").order_by("-number")
            return {"items": bounded([metadata(row) for row in rows[: LIST_LIMIT + 1]])}
    current(actor, repo, name, "contributor")
    attempt, data = files.metadata(request, "version")
    upload = files.receive(request, data)
    with write(actor, repo, name, "contributor") as space:
        if saved := replay(attempt):
            return saved
        check_version(space, data["version"])
        row = store(space, actor.user, upload.filename, upload.sha256, upload.body)
        audit(space, actor.user, "Upload", f"Uploaded file {row.number}.")
        return receipt(attempt, {"id": row.number})


@endpoint("GET")
def detail(request, repo, name, file_id, content=None):
    fields(request)
    actor = request.principal
    with read_snapshot():
        space = current(actor, repo, name)
        row = lookup(space, file_id, content=bool(content))
        if not content:
            return metadata(row)
    files.active_file(row)
    response = files.attachment(row, row.content)
    with read_snapshot():
        files.active_file(lookup(current(actor, repo, name), file_id))
    return response


@endpoint("POST", post=None)
def withdraw(request, repo, name, file_id):
    attempt, data = submission(request, "version")
    with write(request.principal, repo, name, "manager") as space:
        if saved := replay(attempt):
            return saved
        check_version(space, data["version"])
        row = lookup(space, file_id)
        files.active_file(row)
        row.removed_at = timezone.now()
        row.content = None
        row.save(update_fields=["removed_at", "content"])
        audit(space, request.user, "Withdraw", f"Withdrew file {row.number}.")
        return receipt(attempt, {"ok": True})
