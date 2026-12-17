"""Catalog validation and bounded, single-origin script requests."""

import json
import re
import sys
import time
from urllib.parse import urlencode

import gp_community
from gp_http import MAX_JSON, Failure, invalid, strict_json
from gp_personal import LIBRARY_PATHS, PAGE, PAGE_SIZE, library_page
from gp_response import positive, search_cursor, slug
from gp_transfer import UsageError, deadline, read_upload

JSON_LIMIT = 1024 * 1024
PAGE_LIMIT = 100
CREDENTIAL_FIELDS = {
    "password",
    "token",
    "authorization",
    "cookie",
    "sessionid",
    "csrf",
    "csrfmiddlewaretoken",
}
NUMBER = re.compile(r"[1-9][0-9]{0,17}")
ID_SLOT = re.compile(r"\{(?:id|number|[a-z][a-z0-9_]*_id)\}")
SLUG_SLOTS = ("{name}", "{owner}", "{user}")
PROJECTED = ("/repos", "/repos/{id}/issues", "/repos/{id}/pulls")
EXCLUDED = (
    "/account/dispatch-tokens",
    "/account/package-tokens",
    "/account/tokens",
    "/repos/{id}/actions/runs/{run_id}/artifacts/{artifact_id}/content",
    "/repos/{id}/automation/runs/{run_id}/artifacts/{file_id}/content",
    "/repos/{id}/issues/{number}/attachments/{file_id}/content",
    "/repos/{id}/packages/{package_id}/content",
    "/repos/{id}/pulls/{number}/advice-preview",
    "/repos/{id}/pulls/{number}/attachments/{file_id}/content",
    "/repos/{id}/releases/{release_id}/assets/{file_id}/content",
    "/repos/{id}/space-plans/{name}",
    "/repos/{id}/spaces",
    "/repos/{id}/spaces/{name}",
    "/repos/{id}/spaces/{name}/artifacts",
    "/repos/{id}/spaces/{name}/artifacts/{file_id}",
    "/repos/{id}/spaces/{name}/artifacts/{file_id}/content",
    "/repos/{id}/spaces/{name}/audit",
    "/repos/{id}/spaces/{name}/blob",
    "/repos/{id}/spaces/{name}/branches",
    "/repos/{id}/spaces/{name}/files",
    "/repos/{id}/spaces/{name}/files/{file_id}",
    "/repos/{id}/spaces/{name}/files/{file_id}/content",
    "/repos/{id}/spaces/{name}/pulls",
    "/repos/{id}/spaces/{name}/pulls/{number}",
    "/repos/{id}/spaces/{name}/status",
    "/repos/{id}/spaces/{name}/tree",
    "/session",
)
WRITES = (
    "/account/profile",
    "/notifications/{notice_id}/state",
    "/repos/{id}/issues",
    "/repos/{id}/issues/{number}/comments",
    "/repos/{id}/issues/{number}/links",
    "/repos/{id}/issues/{number}/state",
    "/repos/{id}/projects",
    "/repos/{id}/projects/{project_id}/items",
    "/repos/{id}/pulls",
    "/repos/{id}/pulls/{number}/comments",
    "/repos/{id}/pulls/{number}/threads",
    "/repos/{id}/pulls/{number}/threads/{thread_id}/replies",
    "/repos/{id}/pulls/{number}/threads/{thread_id}/state",
    "/repos/{id}/star",
)


def matches(template, path):
    # A pair of placeholders always has a common value (e.g. "1").
    left, right = template.split("/"), path.split("/")
    return len(left) == len(right) and all(
        a == b
        or a in SLUG_SLOTS
        or b in SLUG_SLOTS
        or ID_SLOT.fullmatch(a)
        and (ID_SLOT.fullmatch(b) or NUMBER.fullmatch(b))
        or ID_SLOT.fullmatch(b)
        and NUMBER.fullmatch(a)
        for a, b in zip(left, right, strict=True)
    )


def valid_path(path, *, template=False):
    return (
        isinstance(path, str)
        and path.startswith("/")
        and all(
            slug(part) or template and (part in SLUG_SLOTS or ID_SLOT.fullmatch(part))
            for part in path[1:].split("/")
        )
    )


def valid_operation(row):
    if not (
        isinstance(row, dict)
        and row["method"] in ("GET", "POST")
        and valid_path(row["path"], template=True)
        and isinstance(row["client"], bool)
        and all(isinstance(row[k], str) and row[k] for k in ("access", "response", "replay"))
    ):
        return False
    for key in ("body", "fields", "query"):
        values = row[key]
        if not (
            isinstance(values, list)
            and all(isinstance(v, str) and v for v in values)
            and values == sorted(set(values))
        ):
            return False
    page = row["paging"]
    if page is not None and not (
        isinstance(page, dict)
        and isinstance(page["order"], str)
        and page["order"]
        and page["cursor"] in row["query"]
        and positive(page["max"])
        and type(page["opt_in"]) is bool
    ):
        return False
    return not row["fields"] or (page and page["opt_in"] and "fields" in row["query"])


def catalog(client):
    data = client.api("/schema")
    try:
        limits = data["limits"]
        operations = data["operations"]
        if not (
            type(data["version"]) is int
            and data["version"] == 1
            and data["base"] == "/api/v1"
            and isinstance(limits, dict)
            and all(
                positive(limits[k]) for k in ("json_bytes", "upload_bytes", "git_bytes", "list")
            )
            and isinstance(operations, list)
            and operations
        ):
            raise ValueError
        seen = {}
        for row in operations:
            if time.monotonic() >= client.end:
                raise Failure("transport_error", "Catalog validation exceeded 120 seconds.")
            if not valid_operation(row):
                raise ValueError
            path = row["path"]
            peers = seen.setdefault((row["method"], path.count("/")), [])
            if any(matches(other, path) for other in peers):
                raise ValueError
            peers.append(path)
    except (KeyError, TypeError, ValueError) as error:
        raise invalid("Malformed or unsupported API catalog. Check the host version.") from error
    return data


def read_object(path):
    if path == "-":
        if sys.stdin is None or sys.stdin.isatty():
            raise UsageError("Pipe a JSON object to --input -.")
        with deadline(15):
            raw = sys.stdin.buffer.read(JSON_LIMIT + 1)
    else:
        raw = read_upload(path, JSON_LIMIT)
    if len(raw) > JSON_LIMIT:
        raise UsageError("JSON input exceeds 1 MiB.")
    try:
        data = strict_json(raw.decode("utf-8"), general=True)
        if not isinstance(data, dict) or "request_id" in data:
            raise ValueError
        if any(key.lower() in CREDENTIAL_FIELDS for key in data):
            raise UsageError("Use a dedicated command for credentials.")
        return data
    except (ValueError, RecursionError) as error:
        raise UsageError("Use a UTF-8 JSON object with distinct keys and no request_id.") from error


def input_object(args):
    data = read_object(args.input)
    try:
        body = json.dumps(
            dict(data, request_id=args.request_id), ensure_ascii=False, separators=(",", ":")
        ).encode()
    except (ValueError, RecursionError) as error:
        raise UsageError("Use a UTF-8 JSON object with distinct keys and no request_id.") from error
    if len(body) > JSON_LIMIT:
        raise UsageError("Encoded JSON request exceeds 1 MiB.")
    return body, data.keys()


def prepare(args):
    if not valid_path(args.path):
        raise UsageError("Use a single relative API path such as /repos/7/issues.")
    if args.method == "POST":
        if (
            args.anonymous
            or args.query
            or args.fields is not None
            or args.paginate
            or not args.input
            or not args.request_id
        ):
            raise UsageError("POST requires authentication, --input and --request-id only.")
        if not any(matches(route, args.path) for route in WRITES):
            raise UsageError("Unsupported API write. Use its dedicated command.")
        args.body, args.keys = input_object(args)
        return
    if args.input is not None or args.request_id is not None:
        raise UsageError("GET does not accept --input or --request-id.")
    params = {}
    for arg in args.query:
        key, separator, value = arg.partition("=")
        if key.lower() in CREDENTIAL_FIELDS:
            raise UsageError("Do not put credentials in API queries.")
        if not separator or not key or key in params:
            raise UsageError("Use distinct --query KEY=VALUE arguments.")
        params[key] = value
    if args.fields is not None:
        if "fields" in params:
            raise UsageError("Specify fields only once.")
        params["fields"] = args.fields
    if args.paginate and "before" in params and not NUMBER.fullmatch(params["before"]):
        raise UsageError("Automatic pagination requires a positive decimal before cursor.")
    args.params = params


def operation(args, schema):
    row = next(
        (
            op
            for op in schema["operations"]
            if op["method"] == args.method and matches(op["path"], args.path)
        ),
        None,
    )
    if (
        not row
        or not row["client"]
        or row["response"] not in ("object", "items")
        or row["access"]
        not in (
            "public",
            "read",
            "member",
            "participant",
            "collaborate",
            "push",
            "owner",
            "account",
            "bearer",
        )
        or args.anonymous
        and row["access"] not in ("public", "read")
    ):
        raise UsageError("Unsupported API operation or credential. Check gp schema.")
    page = row["paging"]
    if args.path in LIBRARY_PATHS:
        if (
            row["path"] != args.path
            or row["response"] != "object"
            or row["access"] != "member"
            or page != dict(cursor="page", order="ascending", max=PAGE_SIZE, opt_in=False)
            or row["fields"]
        ):
            raise UsageError("Unsupported library descriptor.")
        if not PAGE.fullmatch(args.params.get("page", "1")):
            raise UsageError("Expected a positive page number of up to nine digits.")
    elif page and (
        page["order"] not in ("ascending", "descending", "ranked")
        or page["cursor"] not in ("before", "after")
    ):
        raise UsageError("Unsupported paging descriptor.")
    if args.method == "POST":
        if (
            row["replay"] not in ("receipt", "pull", "comment")
            or "request_id" not in row["body"]
            or not args.keys <= set(row["body"])
            or "$bytes" in row["body"]
            or len(args.body) > schema["limits"]["json_bytes"]
        ):
            raise UsageError("Unsupported write or input fields. Check gp schema.")
    else:
        if (
            row["replay"] != "none"
            or row["body"]
            or any(matches(path, args.path) for path in EXCLUDED)
        ):
            raise UsageError("Use the dedicated client for this operation.")
        if not args.params.keys() <= set(row["query"]):
            raise UsageError("Unsupported query key. Check gp schema.")
        if "fields" in args.params and (not row["fields"] or row["path"] not in PROJECTED):
            raise UsageError("This route does not support field selection.")
        if args.paginate:
            if (
                not page
                or page["order"] != "descending"
                or page["cursor"] != "before"
                or row["response"] != "items"
                or args.path == "/search/code"
            ):
                raise UsageError("Only descending before pages can be combined.")
            if page["opt_in"]:
                args.params.setdefault("limit", "25")
    return row


def check_result(data, row, params, *, aggregate=False):
    if row["path"] in LIBRARY_PATHS:
        if aggregate or not library_page(data, params):
            raise invalid("Invalid library page or counts.")
        return
    if row["response"] != "items":
        return
    items = data.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise invalid()
    page = row["paging"]
    if page is None or page["opt_in"] and not params:
        return
    if "next" not in data or len(items) > page["max"]:
        raise invalid()
    if (row["path"] in PROJECTED or aggregate) and data.keys() != {"items", "next"}:
        raise invalid()
    if page["cursor"] == "before":
        cursor = data["next"]
        if cursor is not None and (
            not positive(cursor)
            or not items
            or "before" in params
            and (not NUMBER.fullmatch(params["before"]) or cursor >= int(params["before"]))
        ):
            raise invalid("Invalid or non-decreasing page cursor.")
    if row["path"] == "/search/code":
        if any(key in params and not NUMBER.fullmatch(params[key]) for key in ("before", "repo")):
            raise invalid()
        repo = int(params["repo"]) if "repo" in params else None
        before = int(params["before"]) if "before" in params else None
        if not search_cursor(data, repo, before):
            raise invalid("Inconsistent ranked search cursor.")
    if row["path"] in PROJECTED:
        limit = params.get("limit", "25")
        if not NUMBER.fullmatch(limit) or not len(items) <= int(limit) <= 25:
            raise invalid("Unexpected projected page size.")
        fields = params["fields"].split(",") if "fields" in params else row["fields"]
        keys = set(fields)
        if (
            len(keys) != len(fields)
            or not keys <= set(row["fields"])
            or any(item.keys() != keys for item in items)
        ):
            raise invalid("Inconsistent projected fields.")
        key = "id" if row["path"] == "/repos" else "number"
        if key in keys:
            ids = [item[key] for item in items]
            if (
                not all(map(positive, ids))
                or ids != sorted(set(ids), reverse=True)
                or data["next"] is not None
                and data["next"] != ids[-1]
                or "before" in params
                and ids
                and (not NUMBER.fullmatch(params["before"]) or ids[0] >= int(params["before"]))
            ):
                raise invalid("Inconsistent projected row order.")


def read(client, args, row):
    params = dict(args.params)
    items = []
    budget = MAX_JSON
    for _ in range(PAGE_LIMIT):
        path = args.path + ("?" + urlencode(params) if params else "")
        if args.path == "/account/identity" and not params:
            return client.verify()
        data = client.api(path, limit=budget)
        if row["path"] in gp_community.READS and not gp_community.api_read(
            row["path"], args, params, data, client.identity
        ):
            raise invalid("Invalid community response or page cursor.")
        check_result(data, row, params, aggregate=args.paginate)
        if not args.paginate:
            return data
        budget -= client.size
        items.extend(data["items"])
        if time.monotonic() >= client.end:
            raise Failure("page_limit", "Aggregation exceeded 120 seconds.")
        if data["next"] is None:
            return dict(items=items, next=None)
        params["before"] = str(data["next"])
        if budget <= 0:
            break
    raise Failure("page_limit", "Reached 100 pages or 8 MiB.")


def restart_hint(args):
    if args.action != "api" or not args.paginate:
        return ""
    start = args.params.get("before")
    restart = f"--query before={start}" if start else "the first page (omit before)"
    return f" Discard all pages. Restart from {restart} without --paginate and use each next with --query before=ID."


def run(args, client):
    if args.action == "api":
        prepare(args)
    if client.name and client.token:
        client.verify()
    schema = catalog(client)
    if args.action == "schema":
        return schema
    row = operation(args, schema)
    if args.method == "POST":
        try:
            data = client.api(args.path, args.body)
            check_result(data, row, {})
            return data
        except (Failure, KeyboardInterrupt) as error:
            if isinstance(error, KeyboardInterrupt):
                error = Failure("interrupted", "Interrupted.", 130)
            error.request_id = args.request_id
            if not error.status or error.status >= 500 or error.status < 400 or error.status == 408:
                error.detail += f" Outcome unknown for POST {args.path}. Retry only the identical body with --request-id {args.request_id}."
            elif error.status == 429:
                error.detail += f" Repeat POST {args.path} with the same body and --request-id {args.request_id}."
            raise error from None
    if args.path == "/schema":
        return schema
    try:
        return read(client, args, row)
    except (Failure, KeyboardInterrupt, OSError) as error:
        if isinstance(error, KeyboardInterrupt):
            error = Failure("interrupted", "Interrupted.", 130)
        elif isinstance(error, OSError):
            error = Failure("io_error", "Read failed or timed out.")
        if error.code == "invalid_response" or error.status == 413:
            error.detail += " Check the 8 MiB JSON limit."
            if row["path"] in PROJECTED:
                error.detail += " Try --fields or a smaller --query limit=N."
            if row["path"] == "/repos/{id}/pulls/{number}":
                error.detail += " Use gp pr show for a large pull."
        error.detail += restart_hint(args)
        raise error from None
