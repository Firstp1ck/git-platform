"""Direct HTTP requests shared by the dedicated commands and scripting client."""

import http.client
import json
import math
import re
import signal
import time

from gp_response import positive, slug, unique_fields
from gp_transfer import verified_content

MAX_JSON = 8 * 1024 * 1024


class Failure(Exception):
    def __init__(self, code, detail, exit_code=3, *, status=None, retry_after=None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.exit_code = exit_code
        self.status = status
        self.retry_after = retry_after
        self.request_id = None


def invalid(detail="Invalid or incomplete API response."):
    return Failure("invalid_response", detail)


def remaining(end):
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def deadline_expired(signum, frame):
    raise TimeoutError


def reject_number(value):
    raise ValueError("Expected an integer")


def finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Expected a finite number")
    return number


def strict_json(value, *, general=False):
    return json.loads(
        value,
        parse_float=finite_number if general else reject_number,
        parse_constant=reject_number,
        object_pairs_hook=unique_fields,
    )


def _new_connection(scheme, host, timeout, ssl_context=None):
    if scheme == "https":
        if ssl_context is None:
            import ssl

            ssl_context = ssl.create_default_context()
        return http.client.HTTPSConnection(host, timeout=timeout, context=ssl_context), ssl_context
    return http.client.HTTPConnection(host, timeout=timeout), ssl_context


def exchange(
    origin,
    token,
    path,
    body,
    action,
    *,
    upload=None,
    expected=None,
    client=None,
    basic=None,
    limit=MAX_JSON,
):
    transfer = upload is not None or expected is not None
    headers = {
        "Accept": "application/octet-stream, application/json" if expected else "application/json"
    }
    if basic:
        headers = {"Authorization": basic, "Accept": "application/x-git-upload-pack-advertisement"}
    elif token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if upload is not None:
        headers["Content-Type"] = "application/octet-stream"
        headers["X-Upload-Metadata"] = upload
    elif body is not None:
        headers["Content-Type"] = "application/json"
    # Connect directly. No proxy discovery, URL resolution or redirect handling.
    scheme, host = origin.split("://")
    timeout = 60 if transfer else 15
    # A server may retire an idle socket between identity verification and a write.
    # Start each write on a fresh connection and never replay it on disconnect.
    if body is not None and client is not None:
        client.close()
    reusable = (
        body is None
        and client is not None
        and not transfer
        and basic is None
        and client.origin == origin
    )
    # A socket timeout alone allows a peer to keep the CLI waiting byte by byte.
    seconds = 60 if transfer else 30
    if client:
        seconds = min(seconds, remaining(client.end))
    previous = signal.signal(signal.SIGALRM, deadline_expired)
    connection = None
    keep_alive = False
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        method = "GET" if body is None else "POST"
        for attempt in range(2):
            reused = False
            if reusable and client._conn is not None:
                connection = client._conn
                client._conn = None
                connection.timeout = timeout
                reused = True
            else:
                connection, ssl_ctx = _new_connection(
                    scheme, host, timeout, client._ssl_ctx if client is not None else None
                )
                if client is not None and ssl_ctx is not None:
                    client._ssl_ctx = ssl_ctx
            try:
                connection.request(method, path, body, headers)
                response = connection.getresponse()
                break
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ConnectionResetError,
                BrokenPipeError,
            ):
                connection.close()
                connection = None
                if reused and body is None and attempt == 0:
                    continue
                raise
        with response:
            status = response.status
            if client:
                client.retry_after = retry_delay(response.headers)
            if 300 <= status < 400:
                return status, None
            if expected is not None and status == 200:
                return status, verified_content(response, expected)
            # A discussion can include 1,000 comments of 16k escaped code points.
            if action in ("detail", "pulls", "space_pull"):
                limit = 224 * 1024 * 1024
            if status >= 400:
                limit = 64 * 1024
            if response.length is not None and response.length > limit:
                return status, None
            data = response.read(limit + 1)
            if len(data) > limit or response.length:
                return status, None
            if reusable and not response.will_close and 200 <= status < 300:
                keep_alive = True
            if client:
                client.size = len(data)
                if status < 300:
                    kind = headers["Accept"] if basic else "application/json"
                    if (
                        len(response.headers.get_all("Content-Type", [])) != 1
                        or response.headers.get_content_type() != kind
                        or "Content-Encoding" in response.headers
                    ):
                        keep_alive = False
                        return status, None
                    if basic:
                        return status, data
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if connection is not None:
            if keep_alive and client is not None:
                client._conn = connection
            else:
                connection.close()
    try:
        result = strict_json(data.decode("utf-8"), general=client is not None)
    except (ValueError, RecursionError):
        return status, None
    return status, result


def retry_delay(headers):
    values = headers.get_all("Retry-After", [])
    if len(values) == 1 and re.fullmatch(r"[0-9]{1,5}", values[0]):
        delay = int(values[0])
        if 1 <= delay <= 86400:
            return delay
    return None


def api_error(data, token):
    return (
        isinstance(data, dict)
        and data.keys() == {"code", "detail"}
        and isinstance(data["code"], str)
        and re.fullmatch(r"[a-z][a-z0-9_]*", data["code"])
        and isinstance(data["detail"], str)
        and bool(data["detail"].strip())
        and not re.search(r"[\x00\ud800-\udfff]", data["detail"])
        and (token is None or token not in data["code"])
    )


class Client:
    __slots__ = (
        "origin",
        "token",
        "name",
        "source",
        "expected",
        "identity",
        "end",
        "size",
        "retry_after",
        "_conn",
        "_ssl_ctx",
    )

    def __init__(
        self,
        origin,
        token,
        name=None,
        source="environment",
        expected=None,
        identity=None,
        end=None,
        size=0,
        retry_after=None,
    ):
        self.origin = origin
        self.token = token
        self.name = name
        self.source = source
        self.expected = expected
        self.identity = identity
        self.end = time.monotonic() + 120 if end is None else end
        self.size = size
        self.retry_after = retry_after
        self._conn = None
        self._ssl_ctx = None

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __del__(self):
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None

    def api(self, path, body=None, *, action=None, limit=MAX_JSON):
        try:
            status, data = exchange(
                self.origin, self.token, "/api/v1" + path, body, action, client=self, limit=limit
            )
        except (OSError, http.client.HTTPException) as error:
            raise Failure(
                "transport_error",
                f"Request to {self.origin} failed. Check connectivity and trust settings.",
            ) from error
        if not 200 <= status < 300:
            code, detail = "http_error", "Server returned no valid API error."
            if 300 <= status < 400:
                code, detail = "redirect", "Refused HTTP redirect."
            elif api_error(data, self.token):
                code = data["code"]
                detail = (
                    data["detail"][:512]
                    if body is None
                    else "Check the submitted fields and permissions."
                )
            if path == "/account/identity":
                detail = "Identity check failed. Check the selected credential."
            if status == 404 and path in ("/schema", "/account/identity"):
                detail = (
                    "Named accounts require a newer host."
                    if path.endswith("identity")
                    else "This host needs an upgrade for API schema support."
                )
            if status == 429:
                detail = "Try again later."
            if self.token:
                detail = detail.replace(self.token, "[redacted]")
            raise Failure(
                code,
                detail,
                1,
                status=status,
                retry_after=self.retry_after if status in (429, 503) else None,
            )
        if not isinstance(data, dict) or status != 200 and not (body and status == 201):
            raise invalid()
        return data

    def verify(self):
        if self.identity is None:
            data = self.api("/account/identity")
            if not (
                data.keys() == {"user", "scope", "repo_id"}
                and slug(data["user"])
                and (
                    data["scope"] == "account"
                    and data["repo_id"] is None
                    or data["scope"] in ("read", "write")
                    and positive(data["repo_id"])
                )
            ):
                raise invalid("Invalid identity response. Check the host version.")
            if self.expected and self.expected != data["user"]:
                raise Failure("account_mismatch", "Check the token for the selected account.", 2)
            self.identity = data
        return self.identity

    def status(self):
        return dict(name=self.name, source=self.source, origin=self.origin, identity=self.verify())
