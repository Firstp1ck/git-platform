"""Twirp JSON protocol helpers shared by the results services the Actions toolkit calls at
`/twirp/<service>/<method>` on the origin of `ACTIONS_RESULTS_URL`."""

import json
import re

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from ..errors import Problem, invalid
from . import grants

# Twirp error codes and their HTTP statuses (twirp spec v7).
STATUS = {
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


def error(code, msg, reason=None):
    body = {"code": code, "msg": msg}
    if reason:
        body["meta"] = {"reason": reason}
    return JsonResponse(body, status=STATUS[code])


def code_for(problem):
    """The Twirp code for a store or grant Problem. Quota and closed uploads are not retried."""
    if problem.code in STATUS:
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


def body(request):
    if request.content_type != "application/json":
        raise Problem(400, "malformed", "Send the request as Twirp JSON.")
    try:
        parsed = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise Problem(400, "malformed", "The request body is not valid JSON.") from None
    if not isinstance(parsed, dict):
        raise Problem(400, "malformed", "The request body must be a JSON object.")
    return parsed


def value(fields, key):
    """A protojson field, unwrapping the `{"value": ...}` form of wrapper types."""
    found = fields.get(key)
    if isinstance(found, dict) and set(found) == {"value"}:
        found = found["value"]
    return found


def decimal(found, field):
    """A non-negative protojson integer, which int64 fields send as a decimal string."""
    if type(found) is int and found >= 0:
        return found
    if isinstance(found, str) and re.fullmatch("0|[1-9][0-9]{0,18}", found):
        return int(found)
    raise invalid(f"Give {field} as a decimal number.")


def serve(request, service, method, methods, scope):
    """Run one Twirp JSON call of `service` with the job's runtime grant for `scope`.

    `methods` maps a method name to (handler, required level). Unknown methods and requests other
    than POST report `bad_route`; Problems become Twirp errors.
    """
    handler = methods.get(method)
    if handler is None or request.method != "POST":
        return error("bad_route", f"No route for {request.method} {service}/{method}.")
    call, level = handler
    try:
        grant = grants.authenticate_grant(request, kind="runtime", required_scope=scope, required_level=level)
        return JsonResponse(call(request, grant, body(request)))
    except Problem as err:
        return error(code_for(err), err.detail, err.code)


@csrf_exempt
def unknown(request, service, method):
    return error("bad_route", f"No route for {request.method} {service}/{method}.")
