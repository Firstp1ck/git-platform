"""Scoped read-only smart-HTTP Git transport for GitHub Actions checkout (M4).

Serves ONLY authorized branches, tags, and the job's exact synthetic/pinned event ref
via a disposable alternates-backed ref-only bare view. Internal `refs/git-platform/*`
refs, unrelated unreachable objects, private space stores, and host files are never
advertised or reachable. Host hooks and filters are unconditionally disabled.
"""

import re
import tempfile
from pathlib import Path

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from ..access import named
from ..errors import GIT_LIMIT, Limit, Problem, Unavailable, invalid, missing
from ..git import HTTP_TIMEOUT, GitFailure, git, repository_path
from ..models import ActionCompatFailure, ActionSourcePin, Repository
from . import grants

OID_RE = re.compile(r"^[0-9a-f]{40}\Z")
SERVICES = ("git-upload-pack", "git-receive-pack")
CGI_HEADER_LIMIT = 8192


def _record_git_failure(grant, method, path, code, detail):
    try:
        ActionCompatFailure.objects.create(
            repo=grant.repo,
            job=grant.job,
            claim=grant.claim,
            surface="git",
            method=method[:16],
            path=path[:255],
            code=code[:64],
            detail=detail[:512],
        )
    except Exception:
        pass


def _path_conflict(name, other):
    """Whether two ref names cannot both exist as loose refs (equal, or one is the other's directory)."""
    return name == other or name.startswith(other + "/") or other.startswith(name + "/")


def _build_scoped_bare_view(repo, grant, view_dir):
    """Populate a lightweight bare Git ref view backed by `repo/objects` via alternates."""
    src_bare = repository_path(repo).resolve()
    view_path = Path(view_dir)
    (view_path / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (view_path / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (view_path / "refs" / "tags").mkdir(parents=True, exist_ok=True)

    # Point only to this repository's own objects directory (never private spaces!)
    (view_path / "objects" / "info" / "alternates").write_text(
        str(src_bare / "objects") + "\n", encoding="utf-8"
    )
    (view_path / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n"
        "\thooksPath = /dev/null\n\tfsmonitor = false\n"
        "[uploadpack]\n\tallowReachableSHA1InWant = true\n"
        "\tallowAnySHA1InWant = false\n\tallowTipSHA1InWant = true\n"
        "\tallowFilter = true\n",
        encoding="utf-8",
    )

    # Copy HEAD (symbolic or detached) safely
    head_src = src_bare / "HEAD"
    if head_src.is_file():
        head_raw = head_src.read_text(encoding="utf-8", errors="ignore").strip()
        if head_raw.startswith("ref: refs/heads/") or OID_RE.fullmatch(head_raw):
            (view_path / "HEAD").write_text(head_raw + "\n", encoding="utf-8")
        else:
            (view_path / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    else:
        (view_path / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    # Export ONLY public refs/heads/* and refs/tags/* (never refs/git-platform/*!)
    try:
        raw_refs = git(
            "for-each-ref",
            "--format=%(objectname) %(refname)",
            "refs/heads/",
            "refs/tags/",
            repo=repo,
            timeout=5,
        )
    except (GitFailure, Problem, OSError):
        raw_refs = b""

    refs_map = {}
    for line in raw_refs.decode("utf-8", errors="ignore").splitlines():
        oid, _, refname = line.partition(" ")
        if not OID_RE.fullmatch(oid):
            continue
        if not (refname.startswith("refs/heads/") or refname.startswith("refs/tags/")):
            continue
        refs_map[refname] = oid

    # Inject ONLY this job's authorized pinned commit / synthetic PR merge ref (if present)
    plan = grant.job.plan or {}
    source_commit = str(plan.get("source_commit") or "")
    event_ref = str(plan.get("event_ref") or "")
    merge_ref = str(plan.get("merge_ref") or "")

    # Verify the pinned object actually exists in the repository object store before advertising
    def _has_object(oid):
        if not OID_RE.fullmatch(oid):
            return False
        try:
            git("cat-file", "-e", f"{oid}^{{commit}}", repo=repo, timeout=2)
            return True
        except (GitFailure, Problem, OSError):
            return False

    if source_commit and _has_object(source_commit):
        if merge_ref.startswith("refs/pull/") and merge_ref.endswith("/merge"):
            refs_map[merge_ref] = source_commit
        # Also expose pinned commit under a stable synthetic ref if the branch moved or was deleted
        if event_ref and (
            event_ref.startswith("refs/pull/")
            or (event_ref.startswith("refs/heads/") and event_ref not in refs_map)
        ):
            refs_map[event_ref] = source_commit
        refs_map[f"refs/actions/commit/{source_commit}"] = source_commit
        if plan.get("event_name") == "merge_group" and event_ref.startswith("refs/heads/"):
            # The queue's logical ref names the candidate even if a branch shares the name, and a
            # branch that is a path prefix or extension of it cannot coexist with it in the view.
            refs_map = {name: oid for name, oid in refs_map.items() if not _path_conflict(name, event_ref)}
            refs_map[event_ref] = source_commit

    # Also check any ActionSourcePin explicitly bound to this run's event
    pin = (
        ActionSourcePin.objects.filter(repo=repo, commit_oid=source_commit, purged=False)
        .order_by("-id")
        .first()
        if source_commit
        else None
    )
    if pin is not None and pin.ref.startswith("refs/pull/") and pin.ref not in refs_map:
        if _has_object(pin.commit_oid):
            refs_map[pin.ref] = pin.commit_oid

    view_resolved = view_path.resolve()
    for refname, oid in refs_map.items():
        if not refname.startswith("refs/") or ".." in refname.split("/") or refname.endswith("/"):
            continue
        target = (view_path / refname).resolve()
        if view_resolved not in target.parents:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{oid}\n", encoding="utf-8")


def scoped_commit_visible(repo, grant, oid):
    """Return True only when commit `oid` is reachable from a ref the job's scoped Git view advertises.

    REST reads use this so they disclose exactly what scoped smart HTTP would serve
    (`allowReachableSHA1InWant` over the same view), never hidden or unreachable objects.
    """
    if not OID_RE.fullmatch(oid or ""):
        return False
    with tempfile.TemporaryDirectory(prefix="gp-act-vis-") as tmpdir:
        repo_view = Path(tmpdir) / "repo.git"
        repo_view.mkdir(mode=0o700)
        _build_scoped_bare_view(repo, grant, repo_view)
        try:
            out = git(
                "for-each-ref",
                "--count=1",
                "--format=%(refname)",
                f"--contains={oid}",
                env={"GIT_DIR": str(repo_view)},
                timeout=5,
            )
        except (GitFailure, Problem, OSError):
            return False
    return bool(out.strip())


def _scoped_smart_http(request, owner, name, endpoint):
    query = request.META.get("QUERY_STRING", "")
    discovery = endpoint == "info/refs"
    if discovery:
        if request.method != "GET" or query not in {f"service={s}" for s in SERVICES}:
            raise missing()
        service = query.removeprefix("service=")
    else:
        if request.method != "POST" or query or endpoint not in SERVICES:
            raise missing()
        service = endpoint

    # Resolve owner/name safely without disclosing private existence to wrong grants
    target_repo = Repository.objects.select_related("owner", "mode_record").filter(
        named(owner, name)
    ).first()
    if target_repo is None or not target_repo.ready:
        # Authenticate first so unauthenticated probes get 401, not existence oracle
        grants.authenticate_grant(request, kind="api_git", required_scope="contents", required_level="read")
        raise missing()

    required_level = "write" if service == "git-receive-pack" else "read"
    grant = grants.authenticate_grant(
        request,
        kind="api_git",
        repo=target_repo,
        required_scope="contents",
        required_level=required_level,
    )

    if service == "git-receive-pack":
        # M4 explicitly keeps push gated behind a separately tested endpoint & owner policy
        _record_git_failure(
            grant,
            request.method,
            request.path,
            "actions_git_write_disabled",
            "Scoped Actions Git transport is read-only unless explicitly policy-gated.",
        )
        raise Problem(
            403,
            "actions_git_write_disabled",
            "Git push via GITHUB_TOKEN is not enabled on this repository.",
        )

    request_type = f"application/x-{service}-request"
    if not discovery and request.headers.get("Content-Type") != request_type:
        raise invalid("Expected a smart HTTP request.")
    body = b"" if discovery else request.body
    if not discovery and not body:
        raise invalid("Missing Git request body.")
    if len(body) > GIT_LIMIT:
        raise Limit()

    with tempfile.TemporaryDirectory(prefix="gp-act-git-") as tmpdir:
        repo_view = Path(tmpdir) / "repo.git"
        repo_view.mkdir(mode=0o700)
        _build_scoped_bare_view(target_repo, grant, repo_view)

        result = upload_pack(request, repo_view, endpoint, body)

    # Post-I/O reauthorization: catch cancellation, role loss, or lease expiry during fetch!
    grants.authenticate_grant(
        request,
        kind="api_git",
        repo=target_repo,
        required_scope="contents",
        required_level="read",
    )

    return upload_response(result, discovery)


def upload_pack(request, repo_view, endpoint, body, *, deadline=None):
    """Run the read-only CGI exchange on a prepared, disposable bare repository."""
    query = request.META.get("QUERY_STRING", "")
    request_type = "application/x-git-upload-pack-request"
    env = {
        "GIT_HTTP_MAX_REQUEST_BUFFER": str(GIT_LIMIT),
        "GIT_PROJECT_ROOT": str(repo_view.parent),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{repo_view.name}/{endpoint}",
        "QUERY_STRING": query,
        "REQUEST_METHOD": request.method,
        "REMOTE_ADDR": "127.0.0.1",
        "REMOTE_USER": "x-access-token",
    }
    protocol = request.headers.get("Git-Protocol")
    if protocol in ("version=1", "version=2"):
        env["HTTP_GIT_PROTOCOL"] = protocol
    if body:
        env.update(CONTENT_TYPE=request_type, CONTENT_LENGTH=str(len(body)))
        if request.headers.get("Content-Encoding") == "gzip":
            env["HTTP_CONTENT_ENCODING"] = "gzip"

    args = [
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "uploadpack.allowAnySHA1InWant=false",
        "-c",
        "uploadpack.allowReachableSHA1InWant=true",
        "-c",
        "uploadpack.allowFilter=true",
    ]
    return git(
        *args,
        "http-backend",
        env=env,
        body=body,
        timeout=HTTP_TIMEOUT,
        deadline=deadline,
        limit=GIT_LIMIT + CGI_HEADER_LIMIT,
    )


def upload_response(result, discovery):
    headers, delimiter, payload = result.partition(b"\r\n\r\n")
    kind = "advertisement" if discovery else "result"
    content_type = f"application/x-git-upload-pack-{kind}"
    expected = f"Content-Type: {content_type}".encode()
    if not delimiter or len(headers) > CGI_HEADER_LIMIT or expected not in headers.splitlines():
        raise Unavailable("Scoped Actions Git transport")
    if len(payload) > GIT_LIMIT:
        raise Limit()
    return HttpResponse(payload, content_type=content_type)


@csrf_exempt
def scoped_remote(request, owner, name, endpoint):
    """Smart-HTTP Git view for `/_actions/git/<owner>/<name>.git/<endpoint>`."""
    try:
        return _scoped_smart_http(request, owner, name, endpoint)
    except Problem as error:
        response = error.response()
        if error.status == 401:
            response["WWW-Authenticate"] = 'Basic realm="Git Platform Actions"'
        return response


scoped_remote.methods = ("GET", "POST")
