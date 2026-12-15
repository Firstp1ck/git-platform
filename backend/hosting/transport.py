import os
from pathlib import Path

from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from . import receives
from .actions import events as actions_events
from .access import authorized, named, principal, reauthorize
from .api import read_snapshot
from .errors import GIT_LIMIT, Limit, Problem, Unavailable, invalid, missing
from .git import HTTP_TIMEOUT, git, repository_path
from .merges import ensure_resolved
from .models import PendingReceive
from .participation import visibility_changed
from .publication import locked
from .spaces import gateway, storage

SERVICES = ("git-upload-pack", "git-receive-pack")


def protect_branches(work, protected, args, env):
    if not protected:
        return
    refs = ["refs/heads/" + branch for branch in protected]
    present = set(work.run("for-each-ref", "--format=%(refname)", *refs).splitlines())
    missing_refs = []
    for ref in refs:
        if ref.encode() in present:
            args.extend(["-c", "receive.hideRefs=" + ref])
        else:
            missing_refs.append(ref)
    if missing_refs:
        # hideRefs also rejects every descendant of a missing branch.
        # Use only the application-owned update check in this case.
        hooks = Path(__file__).resolve().with_name("receive_hooks")
        if not (hooks / "update").is_file() or not os.access(hooks / "update", os.X_OK):
            raise Unavailable("Branch protection")
        args.extend(["-c", f"core.hooksPath={hooks}"])
        env["GIT_PLATFORM_MISSING_REFS"] = "\n".join(missing_refs)


@csrf_exempt
def remote(request, name, endpoint, owner=None, pk=None):
    try:
        return smart_http(request, owner, name, endpoint, pk=pk)
    except Problem as error:
        response = error.response()
        if error.status == 401:
            response["WWW-Authenticate"] = 'Basic realm="Git"'
        return response


def smart_http(request, owner, name, endpoint, *, pk=None):
    actor = principal(request, "Basic") if not pk else None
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
    capability = "can_push" if service == "git-receive-pack" else None
    token = None
    if pk:
        with read_snapshot():
            token = gateway.private(request, pk, name, capability)
            repo = token.space.repo
        if not token.space.provisioned:
            with locked(token.space) as work:
                space = gateway.private(request, pk, name, capability).space
                storage.provision(space, work.fd)
    else:
        repo = authorized(actor, named(owner, name), capability=capability)
        if capability and repo.mode_record.mode == "hybrid":
            gateway.direct(actor, repo)
    request_type = f"application/x-{service}-request"
    if not discovery and request.headers.get("Content-Type") != request_type:
        raise invalid("Expected a smart HTTP request.")
    root = repository_path(token.space if token else repo)
    env = {
        "GIT_HTTP_MAX_REQUEST_BUFFER": str(GIT_LIMIT),
        "GIT_PROJECT_ROOT": str(root.parent),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{root.name}/{endpoint}",
        "QUERY_STRING": query,
        "REQUEST_METHOD": request.method,
        "REMOTE_ADDR": "127.0.0.1",
    }
    if token or actor.user:
        env["REMOTE_USER"] = token.user.username if token else actor.user.username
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
    options = dict(env=env, body=body, timeout=HTTP_TIMEOUT, limit=GIT_LIMIT + header_limit)
    args = ["-c", "transfer.hideRefs=refs/git-platform"]
    if not capability:
        args.extend(["-c", "uploadpack.hideRefs=!refs/git-platform/proposals"])
    if capability and not discovery and repo.mode_record.mode == "hybrid":
        # Before streaming a large pack Git probes authentication with a
        # flush packet. It carries no ref command and needs no journal entry.
        if body == b"0000" and not request.headers.get("Content-Encoding"):
            return HttpResponse(content_type="application/x-git-receive-pack-result")
        result = gateway.receive(request, actor, repo, args, options, token=token)
    elif capability and not discovery:
        with locked(repo) as work:
            with transaction.atomic():
                current = reauthorize(actor, repo, capability)
                if current.mode_record.version != repo.mode_record.version:
                    raise Problem(409, "mode_changed", "Review the current destination.")
            ensure_resolved(work)
            with transaction.atomic():
                current = reauthorize(actor, repo, capability)
                protected = list(
                    current.mergepolicy_set.filter(protected=True).values_list("branch", flat=True)
                )
            # Discovery must advertise protected tips so senders omit shared history.
            args.extend(["-c", "receive.hideRefs=HEAD"])
            protect_branches(work, protected, args, env)
            baseline = receives.baseline(repo)
            actions_capture = actions_events.begin_receive(
                repo, actor=actor.user if actor else None, origin="http_receive"
            )
            with transaction.atomic():
                reauthorize(actor, repo, capability)
                PendingReceive.objects.create(repo=repo, baseline=baseline)
                actions_events.persist_pending_receive(repo, actions_capture)
            try:
                result = git(*args, "http-backend", pass_fds=(work.fd,), **options)
            except (Problem, OSError) as error:
                failure = error
            else:
                failure = None
                receives.finish(work)
        if failure is not None:
            receives.after_transport_failure(repo)
            raise failure
    else:
        try:
            result = git(*args, "http-backend", **options)
        finally:
            with read_snapshot():
                if token:
                    latest = gateway.private(request, pk, name, capability)
                    if latest.pk != token.pk or latest.space.version != token.space.version:
                        raise Problem(409, "space_changed", "Review the current audience.")
                    current = latest.space.repo
                else:
                    if actor.user:
                        actor.revalidate()
                    current = authorized(
                        actor, named(owner, name), pk=repo.pk, capability=capability
                    )
                if (
                    current.visibility_version != repo.visibility_version
                    or current.mode_record.version != repo.mode_record.version
                ):
                    raise visibility_changed()
    headers, delimiter, payload = result.partition(b"\r\n\r\n")
    kind = "advertisement" if discovery else "result"
    content_type = f"application/x-{service}-{kind}"
    expected = f"Content-Type: {content_type}".encode()
    if not delimiter or len(headers) > header_limit or expected not in headers.splitlines():
        raise Unavailable("Git transport")
    if len(payload) > GIT_LIMIT:
        raise Limit()
    return HttpResponse(payload, content_type=content_type)
