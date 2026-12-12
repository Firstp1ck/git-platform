from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from .access import authorized, token_user
from .errors import GIT_LIMIT, Limit, Problem, Unavailable, invalid, missing
from .git import HTTP_TIMEOUT, git, repository_path

SERVICES = ("git-upload-pack", "git-receive-pack")


@csrf_exempt
def remote(request, owner, name, endpoint):
    try:
        return smart_http(request, owner, name, endpoint)
    except Problem as error:
        response = error.response()
        if error.status == 401:
            response["WWW-Authenticate"] = 'Basic realm="Git"'
        return response


def smart_http(request, owner, name, endpoint):
    user = token_user(request, "Basic")
    query = request.META["QUERY_STRING"]
    uri = request.path + ("?" + query if query else "")
    if request.META.get("REQUEST_URI", uri) != uri:
        raise missing()
    discovery = endpoint == "info/refs"
    if discovery:
        if request.method != "GET" or query not in {f"service={s}" for s in SERVICES}:
            raise missing()
        service = query.removeprefix("service=")
    else:
        if request.method != "POST" or query or endpoint not in SERVICES:
            raise missing()
        service = endpoint
    repo = authorized(user, write=service == "git-receive-pack", owner__username=owner, name=name)
    request_type = f"application/x-{service}-request"
    if not discovery and request.headers.get("Content-Type") != request_type:
        raise invalid("Expected a smart HTTP request.")
    root = repository_path(repo)
    env = {
        "GIT_HTTP_MAX_REQUEST_BUFFER": str(GIT_LIMIT),
        "GIT_PROJECT_ROOT": str(root.parent),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{root.name}/{endpoint}",
        "QUERY_STRING": query,
        "REQUEST_METHOD": request.method,
        "REMOTE_USER": user.username,
        "REMOTE_ADDR": "127.0.0.1",
    }
    protocol = request.headers.get("Git-Protocol")
    if protocol in ("version=1", "version=2"):
        env["HTTP_GIT_PROTOCOL"] = protocol
    body = b"" if discovery else request.body
    if body:
        env.update(CONTENT_TYPE=request_type, CONTENT_LENGTH=str(len(body)))
        if request.headers.get("Content-Encoding") == "gzip":
            env["HTTP_CONTENT_ENCODING"] = "gzip"
    elif not discovery:
        raise invalid("Missing Git request body.")

    header_limit = 8192
    result = git(
        "http-backend", env=env, body=body, timeout=HTTP_TIMEOUT, limit=GIT_LIMIT + header_limit
    )
    headers, delimiter, payload = result.partition(b"\r\n\r\n")
    kind = "advertisement" if discovery else "result"
    content_type = f"application/x-{service}-{kind}"
    expected = f"Content-Type: {content_type}".encode()
    if not delimiter or len(headers) > header_limit or expected not in headers.splitlines():
        raise Unavailable("Git transport")
    if len(payload) > GIT_LIMIT:
        raise Limit()
    return HttpResponse(payload, content_type=content_type)
