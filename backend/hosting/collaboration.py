import json
import re
from uuid import UUID

from . import browse, inbox
from .access import digest, forbidden
from .api import endpoint, fields, newest, submission_data
from .errors import Problem, invalid, missing
from .models import Fork, Receipt

ID = r"[1-9][0-9]{0,17}"
DISCUSSION_LIMIT = 100


def positive(value):
    if not re.fullmatch(ID, value):
        raise invalid("Expected a positive decimal number of up to 18 digits.")
    return int(value)


def cursor(request):
    if "before" in request.GET:
        return positive(fields(request, "before")["before"])
    fields(request)
    return None


def validate_body(body, *, required=True):
    if len(body) > 4000 or (required and not body.strip()):
        raise invalid("Use at most 4,000 characters. Messages cannot be blank.")


def message_data(message):
    return {"id": message.pk, **submission_data(message)}


def set_state(row, state, allowed):
    if state not in allowed:
        raise invalid()
    row.state = state
    row.save(update_fields=["state"])
    return {"ok": True}


def submission(request, *keys):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return make_submission(request, fields(request, "request_id", *keys))


def make_submission(request, data):
    try:
        key = UUID(data.pop("request_id"))
    except ValueError:
        raise invalid("Expected a UUID request ID.") from None
    # Each POST has one canonical path, including every target identifier.
    return Receipt(
        author=request.user,
        request_id=key,
        endpoint=request.path_info,
        payload_digest=digest(json.dumps(data, sort_keys=True)),
    ), data


def optional_fields(request, *required, optional):
    return fields(request, *required, *(key for key in optional if key in request.GET))


def conflict():
    return Problem(409, "request_id_conflict", "The request ID was already used.")


def replay(attempt, *, fork=False):
    saved = Receipt.objects.filter(author=attempt.author, request_id=attempt.request_id).first()
    if saved is None:
        if (
            not fork
            and Fork.objects.filter(
                owner=attempt.author, request_id=attempt.request_id, target__ready=False
            ).exists()
        ):
            raise conflict()
        return None
    if saved.endpoint != attempt.endpoint or saved.payload_digest != attempt.payload_digest:
        raise conflict()
    return saved.response


def record(attempt, operation, *args, **data):
    """Run after authorization, inside the same IMMEDIATE transaction as the write."""
    previous = replay(attempt)
    if previous is not None:
        return previous
    attempt.response = operation(*args, **data)
    attempt.save(force_insert=True)
    return attempt.response


@endpoint("GET")
def search(request, repo):
    return browse.search(repo, **fields(request, "ref", "q"))


@endpoint("GET")
def notifications(request):
    if "before" in request.GET:
        data = fields(request, "state", "before")
        before = positive(data["before"])
    else:
        data = fields(request, "state")
        before = None
    if data["state"] not in ("inbox", "done"):
        raise invalid()
    rows = inbox.notices(request.principal).filter(state=data["state"])
    return newest(rows.select_related("actor", "repo__owner"), before, inbox.notice_data)


@endpoint("POST", atomic_post=True)
def notification_state(request, notice_id):
    notice = inbox.notices(request.principal).filter(pk=notice_id).first()
    if not notice:
        raise missing()
    if request.principal.read_only:
        raise forbidden()
    attempt, data = submission(request, "state")
    return record(attempt, set_state, notice, data["state"], ("inbox", "done"))
