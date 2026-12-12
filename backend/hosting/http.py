import re

from django.conf import settings
from django.core.exceptions import DisallowedHost, RequestDataTooBig
from django.db import DatabaseError
from django.http import FileResponse
from django.utils.cache import add_never_cache_headers

from .errors import GIT_LIMIT, JSON_LIMIT, Limit, Problem, Unavailable, invalid, missing
from .files import UPLOAD_LIMIT, binary_post
from .origin import normalize


def request_origin(request):
    if not settings.HTTPS_ORIGIN:
        return "http://" + request.get_host()
    # The proxy terminates TLS and preserves Host. Never consult forwarded
    # headers, even for the scheme of this loopback hop.
    origin = normalize("https://" + request.META.get("HTTP_HOST", ""))
    if origin != settings.HTTPS_ORIGIN:
        raise DisallowedHost()
    request.META["HTTP_HOST"] = origin.removeprefix("https://")
    request.META["wsgi.url_scheme"] = "https"
    return origin


def valid_origin(request, origin):
    if "HTTP_ORIGIN" not in request.META:
        # Django's HTTPS fallback compares the Referer authority with the
        # normalized Host literally, including any explicit default port.
        referer = request.META.get("HTTP_REFERER", "")
        if settings.HTTPS_ORIGIN and (source := re.match(r"https://[^/?#]+", referer)):
            try:
                authority = normalize(source.group())
            except ValueError:
                return True  # Leave malformed Referers to Django's CSRF check.
            if authority == origin:
                request.META["HTTP_REFERER"] = origin + referer[source.end() :]
        return True
    supplied = request.META["HTTP_ORIGIN"]
    if settings.HTTPS_ORIGIN:
        try:
            supplied = normalize(supplied)
        except ValueError:
            return False
        request.META["HTTP_ORIGIN"] = supplied
    return supplied == origin


def csrf_failure(request, reason=""):
    return Problem(403, "csrf_failed", "Refresh the session and try again.").response()


class PrivateOrigin:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            origin = request_origin(request)
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (DisallowedHost, ValueError):
            response = invalid().response()
        else:
            api_limit = UPLOAD_LIMIT if binary_post(request) else JSON_LIMIT
            if not valid_origin(request, origin):
                response = csrf_failure(request)
            elif length > GIT_LIMIT or (request.path.startswith("/api/") and length > api_limit):
                response = Limit().response()
            else:
                response = self.get_response(request)
        add_never_cache_headers(response)
        return response

    def process_exception(self, request, exception):
        if isinstance(exception, Problem):
            return exception.response()
        if isinstance(exception, RequestDataTooBig):
            return Limit().response()
        if isinstance(exception, (OSError, DatabaseError)):
            return Unavailable("Storage operation").response()


def not_found(request, exception):
    return missing().response()


def bad_request(request, exception):
    return invalid().response()


def failure(request):
    return Unavailable("Request").response()


def web(request, asset=None):
    if request.method not in ("GET", "HEAD"):
        raise missing()
    if asset is None:
        file = settings.WEB_ROOT / "index.html"
        if not file.is_file():
            raise Unavailable("Loading the web build")
    else:
        root = (settings.WEB_ROOT / "assets").resolve()
        if "\0" in asset:
            raise missing()
        file = (root / asset).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            raise missing()
    return FileResponse(file.open("rb"))
