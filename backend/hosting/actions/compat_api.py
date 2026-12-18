"""Local GitHub-compatible REST, bounded GraphQL, and runtime endpoints for Actions jobs (M4).

Completely separate from native `/api/v1/*` routes, session cookies, and native bearer tokens.
Enforces strict verb/route/field allowlists, pagination, query cost bounds, explicit scope
checks, and durable failed-compatibility evidence (`ActionCompatFailure`) on unsupported calls.
"""

import functools
import json
import re

from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from ..access import named
from ..errors import JSON_LIMIT, Limit, Problem
from ..git import GitFailure, git
from ..models import (
    ACTION_DEPLOYMENT_STATES,
    ActionBundle,
    ActionCompatFailure,
    ActionDeployment,
    ActionDeploymentStatus,
    ActionRun,
    Pull,
    Repository,
)
from . import artifact_access, artifact_rpc, deployments, git_compat, grants, sources

MAX_PER_PAGE = 100
DEFAULT_PER_PAGE = 30
MAX_GRAPHQL_BYTES = 16 * 1024
MAX_GRAPHQL_COST = 50
MAX_GRAPHQL_DEPTH = 4
RATE_LIMIT_PER_JOB = grants.API_RATE_LIMIT_PER_GRANT

COMPAT_REST_ALLOWLIST = (
    ("GET", "/_actions/api/v3/repos/{owner}/{name}", "contents", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/git/ref/{ref}", "contents", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/commits/{sha}", "contents", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/pulls", "pull-requests", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/pulls/{number}", "pull-requests", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/actions/runs", "actions", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/actions/runs/{run_id}", "actions", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/actions/runs/{run_id}/artifacts", "actions", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/actions/artifacts/{artifact_id}/zip", "actions", "read"),
    ("GET", "/_actions/api/v3/repos/{owner}/{name}/deployments/{dep_id}/statuses", "deployments", "read"),
    ("POST", "/_actions/api/v3/repos/{owner}/{name}/deployments/{dep_id}/statuses", "deployments", "write"),
)

COMPAT_GRAPHQL_REPO_FIELDS = {
    "id": ("contents", "read"),
    "name": ("contents", "read"),
    "nameWithOwner": ("contents", "read"),
    "defaultBranchRef": ("contents", "read"),
    "ref": ("contents", "read"),
    "pullRequest": ("pull-requests", "read"),
}


def _gh_response(data, *, status=200, headers=None):
    resp = JsonResponse(data, status=status)
    resp["X-GitPlatform-Compat"] = "m4-v1"
    resp["X-RateLimit-Limit"] = str(RATE_LIMIT_PER_JOB)
    if headers:
        for k, v in headers.items():
            resp[k] = v
    return resp


def _rate_headers(view):
    """Report the authenticated grant's live remaining request budget on every compat response."""

    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        resp = view(request, *args, **kwargs)
        remaining = getattr(request, "gp_rate_remaining", None)
        if remaining is not None:
            resp["X-RateLimit-Remaining"] = str(remaining)
        return resp

    return wrapped


def _gh_error(status, code, message, *, grant=None, surface="rest", request=None):
    if grant is not None and request is not None:
        try:
            ActionCompatFailure.objects.create(
                repo=grant.repo,
                job=grant.job,
                claim=grant.claim,
                surface=surface,
                method=request.method[:16],
                path=request.path[:255],
                code=code[:64],
                detail=message[:512],
            )
        except Exception:
            pass
    return _gh_response(
        {
            "message": message,
            "code": code,
            "documentation_url": "https://git-platform.local/wiki/actions",
        },
        status=status,
    )


def _resolve_repo_for_grant(request, owner, name, *, required_scope, required_level="read"):
    target = Repository.objects.select_related("owner", "mode_record").filter(named(owner, name)).first()
    if target is None or not target.ready:
        # Authenticate first so unauthenticated callers get 401
        grants.authenticate_grant(
            request, kind="api_git", required_scope=required_scope, required_level=required_level
        )
        raise Problem(404, "not_found", "Repository not found.")
    grant = grants.authenticate_grant(
        request,
        kind="api_git",
        repo=target,
        required_scope=required_scope,
        required_level=required_level,
    )
    return grant, target


def _parse_pagination(request):
    try:
        per_page = int(request.GET.get("per_page", DEFAULT_PER_PAGE))
        page = int(request.GET.get("page", 1))
    except ValueError:
        raise Problem(400, "actions_invalid_pagination", "per_page and page must be positive integers.") from None
    if not (1 <= per_page <= MAX_PER_PAGE) or page < 1 or page > 1000:
        raise Problem(400, "actions_invalid_pagination", f"per_page must be 1..{MAX_PER_PAGE} and page >= 1.")
    return page, per_page


def _paginate_list(request, items, page, per_page):
    start = (page - 1) * per_page
    end = start + per_page
    sliced = items[start:end]
    headers = {}
    if end < len(items):
        headers["Link"] = f'<{request.path}?page={page + 1}&per_page={per_page}>; rel="next"'
    return sliced, headers


def _parse_json_body(request, *, max_bytes=JSON_LIMIT):
    raw = request.body
    if len(raw) > max_bytes:
        raise Limit()
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        raise Problem(400, "invalid_json", "Request body must be valid UTF-8 JSON.") from None
    if not isinstance(data, dict):
        raise Problem(400, "invalid_json", "Request body must be a JSON object.")
    return data


@csrf_exempt
@_rate_headers
def rest_repo(request, owner, name):
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        _grant, repo = _resolve_repo_for_grant(request, owner, name, required_scope="contents", required_level="read")
        default_ref, _ = sources.default_branch_info(repo)
        default_branch = default_ref.removeprefix("refs/heads/") if default_ref.startswith("refs/heads/") else "main"
        return _gh_response(
            {
                "id": repo.pk,
                "name": repo.name,
                "full_name": f"{repo.owner.username}/{repo.name}",
                "private": repo.visibility != "public",
                "default_branch": default_branch,
                "owner": {"login": repo.owner.username, "id": repo.owner_id},
            }
        )
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
@_rate_headers
def rest_git_ref(request, owner, name, ref):
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        _grant, repo = _resolve_repo_for_grant(request, owner, name, required_scope="contents", required_level="read")
        if "\0" in ref or ".." in ref or ref.startswith("git-platform"):
            return _gh_error(404, "ref_not_found", "Reference not found.")
        full_ref = f"refs/{ref}" if not ref.startswith("refs/") else ref
        if not (full_ref.startswith("refs/heads/") or full_ref.startswith("refs/tags/")):
            return _gh_error(404, "ref_not_found", "Reference not found.")
        try:
            oid = git("rev-parse", "--verify", "--quiet", full_ref, repo=repo, timeout=3).decode("ascii").strip()
            obj_type = git("cat-file", "-t", oid, repo=repo, timeout=2).decode("ascii").strip()
        except (GitFailure, Problem, OSError):
            return _gh_error(404, "ref_not_found", "Reference not found.")
        return _gh_response({"ref": full_ref, "object": {"sha": oid, "type": obj_type}})
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
@_rate_headers
def rest_commit(request, owner, name, sha):
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        grant, repo = _resolve_repo_for_grant(request, owner, name, required_scope="contents", required_level="read")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return _gh_error(422, "invalid_sha", "Expected a 40-character lowercase commit SHA.")
        if not git_compat.scoped_commit_visible(repo, grant, sha):
            return _gh_error(404, "commit_not_found", "Commit not found.")
        try:
            raw = git(
                "show",
                "-s",
                "--format=%H%x00%T%x00%P%x00%an%x00%ae%x00%s",
                f"{sha}^{{commit}}",
                repo=repo,
                timeout=3,
            ).decode("utf-8", errors="replace")
        except (GitFailure, Problem, OSError):
            return _gh_error(404, "commit_not_found", "Commit not found.")
        parts = raw.rstrip("\n").split("\x00")
        if len(parts) != 6:
            return _gh_error(404, "commit_not_found", "Commit not found.")
        c_sha, tree_sha, parents_str, author_name, author_email, subject = parts
        return _gh_response(
            {
                "sha": c_sha,
                "commit": {
                    "tree": {"sha": tree_sha},
                    "author": {"name": author_name, "email": author_email},
                    "message": subject,
                },
                "parents": [{"sha": p} for p in parents_str.split() if p],
            }
        )
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


def _serialize_pull(repo, pull):
    state = pull.lifecycle.state if hasattr(pull, "lifecycle") else "open"
    base_oid = ""
    head_oid = ""
    try:
        base_oid = git("rev-parse", "--verify", f"refs/heads/{pull.base}", repo=repo, timeout=2).decode("ascii").strip()
    except (GitFailure, Problem, OSError):
        pass
    if not pull.external:
        try:
            head_oid = git("rev-parse", "--verify", f"refs/heads/{pull.head}", repo=repo, timeout=2).decode("ascii").strip()
        except (GitFailure, Problem, OSError):
            pass
    return {
        "number": pull.number,
        "state": state,
        "title": pull.title,
        "body": pull.body,
        "user": {"login": pull.author.username},
        "base": {"ref": pull.base, "sha": base_oid},
        "head": {"ref": pull.head, "sha": head_oid},
    }


@csrf_exempt
@_rate_headers
def rest_pulls(request, owner, name, number=None):
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        _grant, repo = _resolve_repo_for_grant(
            request, owner, name, required_scope="pull-requests", required_level="read"
        )
        if number is not None:
            pull = Pull.objects.select_related("author", "lifecycle").filter(repo=repo, number=number).first()
            if pull is None:
                return _gh_error(404, "pull_not_found", "Pull request not found.")
            return _gh_response(_serialize_pull(repo, pull))
        page, per_page = _parse_pagination(request)
        pulls = list(
            Pull.objects.select_related("author", "lifecycle").filter(repo=repo).order_by("-number")
        )
        sliced, headers = _paginate_list(request, pulls, page, per_page)
        return _gh_response({"items": [_serialize_pull(repo, p) for p in sliced]}, headers=headers)
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


def _serialize_action_run(run):
    latest = run.attempts.order_by("-attempt_number").first()
    return {
        "id": run.pk,
        "run_number": run.number,
        "event": run.event_name,
        "path": run.path,
        "head_sha": run.source_commit,
        "status": latest.status if latest else "pending",
        "run_attempt": latest.attempt_number if latest else 1,
        "created_at": run.created_at.isoformat(),
    }


@csrf_exempt
@_rate_headers
def rest_actions_runs(request, owner, name, run_id=None, artifacts=False):
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        grant, repo = _resolve_repo_for_grant(
            request, owner, name, required_scope="actions", required_level="read"
        )
        if run_id is not None:
            run = ActionRun.objects.filter(repo=repo, pk=run_id).first()
            if run is None:
                return _gh_error(404, "run_not_found", "Workflow run not found.")
            if artifacts:
                return _run_artifacts(request, grant, owner, name, run)
            return _gh_response(_serialize_action_run(run))
        page, per_page = _parse_pagination(request)
        runs = list(ActionRun.objects.filter(repo=repo).order_by("-id"))
        sliced, headers = _paginate_list(request, runs, page, per_page)
        return _gh_response(
            {"total_count": len(runs), "workflow_runs": [_serialize_action_run(r) for r in sliced]},
            headers=headers,
        )
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


def _iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


def _serialize_artifact(request, owner, name, row):
    run = row.reservation.job.attempt.run
    url = request.build_absolute_uri(f"/_actions/api/v3/repos/{owner}/{name}/actions/artifacts/{row.pk}")
    return {
        "id": row.pk,
        "name": row.filename,
        "size_in_bytes": row.size,
        "url": url,
        "archive_download_url": f"{url}/zip",
        "expired": False,
        "digest": f"sha256:{row.sha256}",
        "created_at": _iso(row.reservation.closed_at),
        "updated_at": _iso(row.reservation.closed_at),
        "expires_at": _iso(row.expires_at),
        "workflow_run": {
            "id": run.pk,
            "repository_id": run.repo_id,
            "head_repository_id": run.repo_id,
            "head_sha": run.source_commit,
        },
    }


def _run_artifacts(request, grant, owner, name, run):
    """List `run`'s artifacts readable by `grant` (see `artifact_access`), optionally one `name`.

    A run whose artifacts are not readable at all fails the job instead of listing nothing, so
    download-artifact cannot succeed without downloading.
    """
    page, per_page = _parse_pagination(request)
    try:
        rows = artifact_access.run_artifacts(grant, run)
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail, grant=grant, request=request)
    wanted = request.GET.get("name")
    if wanted is not None:
        rows = [row for row in rows if row.filename == wanted]
    sliced, headers = _paginate_list(request, rows, page, per_page)
    return _gh_response(
        {"total_count": len(rows), "artifacts": [_serialize_artifact(request, owner, name, row) for row in sliced]},
        headers=headers,
    )


@csrf_exempt
@_rate_headers
def rest_artifact_zip(request, owner, name, artifact_id):
    """Redirect to a signed download URL for an artifact of another run, as GitHub's API does.

    download-artifact disables redirects and requires the 302. The URL is bound to the API grant,
    so each transfer rechecks the job and the cross-run rule.
    """
    try:
        if request.method != "GET":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
        grant, repo = _resolve_repo_for_grant(request, owner, name, required_scope="actions", required_level="read")
        row = artifact_access.find(repo, artifact_id)
        if row is None:
            return _gh_error(404, "artifact_not_found", "Artifact not found.")
        try:
            readable = artifact_access.run_artifacts(grant, row.reservation.job.attempt.run)
        except Problem as err:
            return _gh_error(err.status, err.code, err.detail, grant=grant, request=request)
        if not any(candidate.pk == row.pk for candidate in readable):
            return _gh_error(404, "artifact_not_found", "Artifact not found.")
        expires_at = min(timezone.now() + artifact_rpc.DOWNLOAD_TTL, row.expires_at)
        response = HttpResponse(status=302)
        response["Location"] = artifact_rpc.signed_url(request, row.reservation.token, "r", expires_at, grant=grant)
        return response
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
@_rate_headers
def rest_deployment_statuses(request, owner, name, dep_id):
    try:
        if request.method == "GET":
            _grant, repo = _resolve_repo_for_grant(
                request, owner, name, required_scope="deployments", required_level="read"
            )
            page, per_page = _parse_pagination(request)
            if not ActionDeployment.objects.filter(repo=repo, pk=dep_id).exists():
                return _gh_error(404, "deployment_not_found", "Deployment not found.")
            rows = list(
                ActionDeploymentStatus.objects.filter(repo=repo, deployment_id=dep_id).order_by("-id")
            )
            sliced, headers = _paginate_list(request, rows, page, per_page)
            return _gh_response(
                {
                    "items": [
                        {
                            "id": r.pk,
                            "deployment_id": r.deployment_id,
                            "state": r.state,
                            "environment": r.environment,
                            "description": r.description,
                            "target_url": r.target_url,
                            "created_at": r.created_at.isoformat(),
                        }
                        for r in sliced
                    ]
                },
                headers=headers,
            )
        if request.method == "POST":
            grant, repo = _resolve_repo_for_grant(
                request, owner, name, required_scope="deployments", required_level="write"
            )
            # A job reports on deployments of its own run; GitHub allows any deployment of the
            # repository, but other runs' deployments carry approvals this job never had.
            deployment = ActionDeployment.objects.filter(
                repo=repo, pk=dep_id, job__attempt__run_id=grant.job.attempt.run_id
            ).first()
            if deployment is None:
                return _gh_error(404, "deployment_not_found", "Deployment not found.", grant=grant, request=request)
            data = _parse_json_body(request)
            state = data.get("state")
            if state not in ACTION_DEPLOYMENT_STATES:
                return _gh_error(
                    422,
                    "invalid_deployment_state",
                    f"Deployment state must be one of {ACTION_DEPLOYMENT_STATES}.",
                    grant=grant,
                    request=request,
                )
            env_name = deployment.environment_name
            desc = str(data.get("description") or "")[:255]
            target_url = str(data.get("log_url") or data.get("target_url") or "")
            if target_url and deployments.acceptable_url(target_url) is None:
                return _gh_error(422, "invalid_target_url", "target_url must use https or loopback http.", grant=grant, request=request)
            with transaction.atomic():
                row = ActionDeploymentStatus.objects.create(
                    repo=repo,
                    deployment_id=dep_id,
                    run=grant.job.attempt.run,
                    job=grant.job,
                    environment=env_name,
                    state=state,
                    description=desc,
                    target_url=target_url,
                    creator=grant.job.attempt.actor,
                )
            return _gh_response(
                {
                    "id": row.pk,
                    "deployment_id": row.deployment_id,
                    "state": row.state,
                    "environment": row.environment,
                    "description": row.description,
                    "target_url": row.target_url,
                    "created_at": row.created_at.isoformat(),
                },
                status=201,
            )
        grant = grants.authenticate_grant(request, kind="api_git")
        return _gh_error(405, "actions_compat_method_not_allowed", "Method not allowed.", grant=grant, request=request)
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
@_rate_headers
def rest_unsupported(request, rest=""):
    """Catch-all for unsupported compatibility REST routes: explicit error + durable failure evidence."""
    try:
        grant = grants.authenticate_grant(request, kind="api_git")
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)
    return _gh_error(
        501,
        "actions_compat_unsupported",
        f"Compatibility REST endpoint {request.method} /_actions/api/v3/{rest} is unsupported.",
        grant=grant,
        surface="rest",
        request=request,
    )


# ---------------------------------------------------------------------------
# Bounded GraphQL endpoint (`POST /_actions/graphql`)
# ---------------------------------------------------------------------------

_GQL_TOKEN_RE = re.compile(
    r'\s*(?:(#[^\n]*)|([{}():,])|"((?:[^"\\]|\\.)*)"|(-?\d+)|([A-Za-z_][A-Za-z0-9_]*))'
)


def _tokenize_graphql(src):
    tokens = []
    pos = 0
    n = len(src)
    while pos < n:
        m = _GQL_TOKEN_RE.match(src, pos)
        if not m:
            if src[pos].isspace():
                pos += 1
                continue
            raise Problem(400, "graphql_syntax_error", f"Unexpected character at position {pos}.")
        pos = m.end()
        if m.group(1):
            continue  # comment
        if m.group(2):
            tokens.append(("PUNCT", m.group(2)))
        elif m.group(3) is not None:
            tokens.append(("STRING", m.group(3)))
        elif m.group(4) is not None:
            tokens.append(("INT", int(m.group(4))))
        elif m.group(5) is not None:
            tokens.append(("NAME", m.group(5)))
    return tokens


class _GqlParser:
    def __init__(self, tokens, variables):
        self.tokens = tokens
        self.pos = 0
        self.variables = variables or {}
        self.cost = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def consume(self, kind=None, value=None):
        tok = self.peek()
        if tok is None:
            raise Problem(400, "graphql_syntax_error", "Unexpected end of GraphQL query.")
        if kind and tok[0] != kind:
            raise Problem(400, "graphql_syntax_error", f"Expected {kind}, got {tok[0]}.")
        if value and tok[1] != value:
            raise Problem(400, "graphql_syntax_error", f"Expected {value!r}, got {tok[1]!r}.")
        self.pos += 1
        return tok

    def parse_document(self):
        tok = self.peek()
        if tok is None:
            raise Problem(400, "graphql_syntax_error", "Empty GraphQL query.")
        if tok[0] == "NAME":
            if tok[1] == "mutation":
                raise Problem(403, "graphql_mutation_forbidden", "GraphQL mutations are unsupported.")
            if tok[1] == "subscription":
                raise Problem(403, "graphql_subscription_forbidden", "GraphQL subscriptions are unsupported.")
            if tok[1] == "query":
                self.consume("NAME", "query")
                if self.peek() and self.peek()[0] == "NAME":
                    self.consume("NAME")
                if self.peek() and self.peek() == ("PUNCT", "("):
                    # Skip variable definitions block safely
                    self.consume("PUNCT", "(")
                    depth = 1
                    while depth > 0:
                        t = self.consume()
                        if t == ("PUNCT", "("):
                            depth += 1
                        elif t == ("PUNCT", ")"):
                            depth -= 1
        fields = self.parse_selection_set(depth=1)
        if self.peek() is not None:
            raise Problem(400, "graphql_syntax_error", "Trailing tokens after GraphQL selection set.")
        return fields

    def parse_selection_set(self, *, depth):
        if depth > MAX_GRAPHQL_DEPTH:
            raise Problem(400, "graphql_depth_exceeded", f"GraphQL query exceeds maximum depth {MAX_GRAPHQL_DEPTH}.")
        self.consume("PUNCT", "{")
        items = []
        while self.peek() and self.peek() != ("PUNCT", "}"):
            if self.peek() == ("PUNCT", ","):
                self.consume("PUNCT", ",")
                continue
            name = self.consume("NAME")[1]
            if name.startswith("__"):
                raise Problem(403, "graphql_introspection_forbidden", "GraphQL introspection fields are disabled.")
            self.cost += 1
            if self.cost > MAX_GRAPHQL_COST:
                raise Problem(400, "graphql_cost_exceeded", f"GraphQL query exceeds max cost {MAX_GRAPHQL_COST}.")
            args = {}
            if self.peek() == ("PUNCT", "("):
                self.consume("PUNCT", "(")
                while self.peek() and self.peek() != ("PUNCT", ")"):
                    if self.peek() == ("PUNCT", ","):
                        self.consume("PUNCT", ",")
                        continue
                    ak = self.consume("NAME")[1]
                    self.consume("PUNCT", ":")
                    vt = self.consume()
                    if vt[0] in ("STRING", "INT"):
                        args[ak] = vt[1]
                    else:
                        raise Problem(400, "graphql_unsupported_arg", f"Unsupported argument value for {ak}.")
                self.consume("PUNCT", ")")
            children = []
            if self.peek() == ("PUNCT", "{"):
                children = self.parse_selection_set(depth=depth + 1)
            items.append({"name": name, "args": args, "children": children})
        self.consume("PUNCT", "}")
        return items


@csrf_exempt
@_rate_headers
def graphql_endpoint(request):
    grant = None
    try:
        if request.method != "POST":
            grant = grants.authenticate_grant(request, kind="api_git")
            return _gh_error(
                405, "actions_compat_method_not_allowed", "GraphQL requires POST.",
                grant=grant, surface="graphql", request=request,
            )
        grant = grants.authenticate_grant(request, kind="api_git")
        data = _parse_json_body(request, max_bytes=MAX_GRAPHQL_BYTES)
        query = data.get("query")
        if not isinstance(query, str) or not query.strip():
            return _gh_error(
                400, "graphql_missing_query", "Expected non-empty 'query' string.",
                grant=grant, surface="graphql", request=request,
            )
        if len(query.encode("utf-8")) > MAX_GRAPHQL_BYTES:
            return _gh_error(
                413, "graphql_query_too_large", "GraphQL query exceeds 16 KiB limit.",
                grant=grant, surface="graphql", request=request,
            )

        tokens = _tokenize_graphql(query)
        parser = _GqlParser(tokens, data.get("variables"))
        root_fields = parser.parse_document()

        result = {}
        for rf in root_fields:
            if rf["name"] != "repository":
                return _gh_error(
                    400,
                    "graphql_field_unsupported",
                    f"GraphQL root field {rf['name']!r} is outside the local allowlist.",
                    grant=grant,
                    surface="graphql",
                    request=request,
                )
            owner = rf["args"].get("owner")
            repo_name = rf["args"].get("name")
            if not isinstance(owner, str) or not isinstance(repo_name, str):
                return _gh_error(
                    400, "graphql_invalid_args", "repository(owner, name) requires string arguments.",
                    grant=grant, surface="graphql", request=request,
                )
            target = Repository.objects.select_related("owner").filter(named(owner, repo_name)).first()
            if target is None or target.pk != grant.repo_id:
                return _gh_error(
                    403, "actions_cross_repo_forbidden", "GraphQL query cannot access another repository.",
                    grant=grant, surface="graphql", request=request,
                )

            repo_out = {}
            for cf in rf["children"]:
                fname = cf["name"]
                if fname not in COMPAT_GRAPHQL_REPO_FIELDS:
                    return _gh_error(
                        400,
                        "graphql_field_unsupported",
                        f"GraphQL repository field {fname!r} is outside the local allowlist.",
                        grant=grant,
                        surface="graphql",
                        request=request,
                    )
                req_scope, req_level = COMPAT_GRAPHQL_REPO_FIELDS[fname]
                if not grants.scope_allows(grant.scopes, req_scope, req_level):
                    return _gh_error(
                        403,
                        "actions_insufficient_scope",
                        f"GraphQL field {fname!r} requires {req_scope}:{req_level}.",
                        grant=grant,
                        surface="graphql",
                        request=request,
                    )
                if fname == "id":
                    repo_out["id"] = str(target.pk)
                elif fname == "name":
                    repo_out["name"] = target.name
                elif fname == "nameWithOwner":
                    repo_out["nameWithOwner"] = f"{target.owner.username}/{target.name}"
                elif fname == "defaultBranchRef":
                    dref, doid = sources.default_branch_info(target)
                    bname = dref.removeprefix("refs/heads/") if dref.startswith("refs/heads/") else ""
                    repo_out["defaultBranchRef"] = (
                        _resolve_gql_ref_children(cf["children"], bname, doid, grant, request)
                        if bname
                        else None
                    )
                elif fname == "ref":
                    qname = cf["args"].get("qualifiedName")
                    if not isinstance(qname, str) or not (
                        qname.startswith("refs/heads/") or qname.startswith("refs/tags/")
                    ):
                        repo_out["ref"] = None
                    else:
                        try:
                            oid = git("rev-parse", "--verify", "--quiet", qname, repo=target, timeout=2).decode("ascii").strip()
                            short = qname.split("/", 2)[-1]
                            repo_out["ref"] = _resolve_gql_ref_children(cf["children"], short, oid, grant, request)
                        except (GitFailure, Problem, OSError):
                            repo_out["ref"] = None
                elif fname == "pullRequest":
                    pr_num = cf["args"].get("number")
                    if not isinstance(pr_num, int) or pr_num <= 0:
                        return _gh_error(
                            400, "graphql_invalid_args", "pullRequest(number) requires a positive integer.",
                            grant=grant, surface="graphql", request=request,
                        )
                    pr = Pull.objects.select_related("author", "lifecycle").filter(repo=target, number=pr_num).first()
                    if pr is None:
                        repo_out["pullRequest"] = None
                    else:
                        ser = _serialize_pull(target, pr)
                        pr_allowed = {
                            "number": ser["number"],
                            "title": ser["title"],
                            "state": ser["state"].upper(),
                            "headRefOid": ser["head"]["sha"],
                            "baseRefOid": ser["base"]["sha"],
                        }
                        pr_out = {}
                        for pf in cf["children"]:
                            if pf["name"] not in pr_allowed:
                                return _gh_error(
                                    400,
                                    "graphql_field_unsupported",
                                    f"GraphQL pullRequest field {pf['name']!r} is unsupported.",
                                    grant=grant,
                                    surface="graphql",
                                    request=request,
                                )
                            pr_out[pf["name"]] = pr_allowed[pf["name"]]
                        repo_out["pullRequest"] = pr_out
            result["repository"] = repo_out

        return _gh_response({"data": result})
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail, grant=grant, surface="graphql", request=request)


def _resolve_gql_ref_children(children, short_name, oid, grant, request):
    out = {}
    for ch in children:
        if ch["name"] == "name":
            out["name"] = short_name
        elif ch["name"] == "target":
            tgt = {}
            for tc in ch["children"]:
                if tc["name"] == "oid":
                    tgt["oid"] = oid
                else:
                    raise Problem(400, "graphql_field_unsupported", f"Unsupported target field {tc['name']!r}.")
            out["target"] = tgt
        else:
            raise Problem(400, "graphql_field_unsupported", f"Unsupported ref field {ch['name']!r}.")
    return out


# ---------------------------------------------------------------------------
# Runner runtime endpoints (`/_actions/runtime/...`)
# ---------------------------------------------------------------------------

@csrf_exempt
def runtime_renew_transfer_grant(request):
    try:
        if request.method != "POST":
            return _gh_error(405, "method_not_allowed", "Expected POST.")
        return _gh_response(grants.renew_transfer_grant(request))
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
def runtime_bundle_download(request, digest_hex):
    """Serve a reviewed immutable ActionBundle archive strictly by verified SHA-256."""
    try:
        if request.method != "GET":
            return _gh_error(405, "method_not_allowed", "Expected GET.")
        grants.authenticate_grant(request, kind="transfer", required_scope="bundles", required_level="read")
        if not re.fullmatch(r"[0-9a-f]{64}", digest_hex):
            return _gh_error(400, "invalid_digest", "Expected a 64-hex SHA-256 digest.")
        bundle = ActionBundle.objects.filter(content_sha256=digest_hex, approved=True).first()
        if bundle is None:
            return _gh_error(404, "bundle_not_found", "Reviewed action bundle not found.")
        resp = HttpResponse(bytes(bundle.archive_bytes), content_type="application/gzip")
        resp["X-Bundle-SHA256"] = bundle.content_sha256
        return resp
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)


@csrf_exempt
def runtime_unsupported(request, rest=""):
    try:
        grant = grants.authenticate_grant(request, kind=grants.runtime_kind(request))
    except Problem as err:
        return _gh_error(err.status, err.code, err.detail)
    if rest.startswith("_apis/artifactcache"):
        # Cache service v1 would otherwise read as a miss; the recorded failure fails the job.
        return _gh_error(
            501,
            "actions_cache_legacy_protocol",
            "Cache service v1 (_apis/artifactcache) is not supported; use actions/cache v4 or later, "
            "which uses cache service v2.",
            grant=grant,
            surface="runtime",
            request=request,
        )
    return _gh_error(
        501,
        "actions_runtime_unsupported",
        f"Runtime endpoint {request.method} /_actions/runtime/{rest} is unsupported in M4.",
        grant=grant,
        surface="runtime",
        request=request,
    )
