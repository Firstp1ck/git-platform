import gzip
import mimetypes
import re
from collections import OrderedDict
from threading import Lock

from django.conf import settings
from django.core.exceptions import DisallowedHost, RequestDataTooBig
from django.db import DatabaseError
from django.http import FileResponse, HttpResponse
from django.utils.cache import add_never_cache_headers, patch_vary_headers

from .artifact_store import FILE_LIMIT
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
            # Signed artifact transfers carry up to one artifact file and cache transfers one
            # archive, which the cache store bounds; other runtime calls are JSON.
            is_blob = request.path.startswith("/_actions/runtime/blob/")
            is_archive = request.path.startswith("/_actions/runtime/cache/")
            is_compat_json = not (is_blob or is_archive) and request.path.startswith(
                ("/_actions/api/", "/_actions/graphql", "/_actions/runtime/", "/twirp/")
            )
            if not valid_origin(request, origin):
                response = csrf_failure(request)
            elif (
                length > GIT_LIMIT
                or (request.path.startswith("/api/") and length > api_limit)
                or (is_compat_json and length > JSON_LIMIT)
                or (is_blob and length > FILE_LIMIT)
            ):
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


_GZIP_ACCEPT = re.compile(r"(?:^|,)\s*gzip(?:\s*;\s*q=([0-9.]+))?(?:\s*,|\s*$)", re.IGNORECASE)
_GZIP_CACHE: OrderedDict[tuple[str, int, int], tuple[bytes, str]] = OrderedDict()
_GZIP_LOCK = Lock()
_GZIP_CACHE_MAX = 64
_GZIP_MIN_BYTES = 1024


def _accepts_gzip(request):
    header = request.headers.get("Accept-Encoding", "")
    if "gzip" not in header.lower():
        return False
    match = _GZIP_ACCEPT.search(header)
    if not match:
        return False
    if match.group(1) is not None:
        try:
            return float(match.group(1)) > 0
        except ValueError:
            return False
    return True


def _gzipped_asset(file):
    info = file.stat()
    if info.st_size < _GZIP_MIN_BYTES:
        return None
    key = (str(file), info.st_mtime_ns, info.st_size)
    with _GZIP_LOCK:
        cached = _GZIP_CACHE.get(key)
        if cached is not None:
            _GZIP_CACHE.move_to_end(key)
            return cached
    raw = file.read_bytes()
    compressed = gzip.compress(raw, compresslevel=6)
    if len(compressed) >= len(raw):
        return None
    content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    entry = (compressed, content_type)
    with _GZIP_LOCK:
        _GZIP_CACHE[key] = entry
        _GZIP_CACHE.move_to_end(key)
        while len(_GZIP_CACHE) > _GZIP_CACHE_MAX:
            _GZIP_CACHE.popitem(last=False)
    return entry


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
        if file.suffix in (".js", ".css") and _accepts_gzip(request):
            if entry := _gzipped_asset(file):
                compressed, content_type = entry
                response = HttpResponse(
                    b"" if request.method == "HEAD" else compressed,
                    content_type=content_type,
                )
                response["Content-Encoding"] = "gzip"
                response["Content-Length"] = str(len(compressed))
                patch_vary_headers(response, ("Accept-Encoding",))
                return response
    response = FileResponse(file.open("rb"))
    if file.suffix in (".js", ".css"):
        patch_vary_headers(response, ("Accept-Encoding",))
    return response
