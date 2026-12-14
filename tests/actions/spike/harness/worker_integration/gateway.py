"""Trusted service gateway in front of the local protocol double.

The gateway runs in the supervisor's outer domain. It owns two listeners:

* worker: reachable only from the Worker domain, for the run service and
  action download routes the Worker itself calls.
* workload: bound inside the job network namespace, for the routes steps
  call (artifact v4/v5 and cache v2 Twirp, blob transfer, git read).

Each request is classified before anything is forwarded. A route on the
wrong listener, a missing or forged runtime token, an artifact request for
another run, a blob URL the gateway did not sign, a git write and the legacy
v1 cache or v3 artifact protocols are refused with a named decision. The
decisions, not the double's log, are the gateway observations the validator
compares with the frozen expectations.

Runtime tokens are HS256 JWTs signed with a per-run key the gateway holds.
The actions toolkit decodes (never verifies) the token to read its run and
job backend IDs from the Actions.Results scope, so the claim layout matches
what runner-job.mjs produced for M0; only the signature is new.

Standard library only: this runs on the stock guest Python.
"""

import base64
import hashlib
import hmac
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

ARTIFACT = "github.actions.results.api.v1.ArtifactService"
CACHE = "github.actions.results.api.v1.CacheService"
ARTIFACT_METHODS = {"CreateArtifact", "FinalizeArtifact", "ListArtifacts", "GetSignedArtifactURL"}
CACHE_METHODS = {"GetCacheEntryDownloadURL", "CreateCacheEntry", "FinalizeCacheEntryUpload"}
MAX_BODY = 64 * 1024 * 1024
MAX_JSON_BODY = 1024 * 1024
WORKER_ROUTES = (
    ("POST", re.compile(r"/run/completejob"), "worker:completejob"),
    ("POST", re.compile(r"/run/renewjob"), "worker:renewjob"),
    ("POST", re.compile(r"/actions/build/[^/]+/jobs/[^/]+/runnerresolve/actions"), "worker:resolve"),
    ("GET", re.compile(r"/actions-tarball/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[0-9a-f]{40}\.tar\.gz"),
     "worker:action-tarball"),
)
GIT_ROUTE = re.compile(r"/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/(info/refs|git-upload-pack|git-receive-pack)")
BLOB_ROUTE = re.compile(r"/blob/((?:artifact|cache)-[0-9]+)")


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint_token(key, run_backend, job_backend, not_before, expires):
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"scp": f"Actions.GenericRead:{run_backend} Actions.Results:{run_backend}:{job_backend}",
              "iss": "gp-m0-gateway", "nbf": not_before, "exp": expires}
    payload = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    signature = _b64(hmac.new(key, f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def verify_token(key, token, now):
    """Return (run_backend, job_backend) for a token this gateway signed and that is valid now, else None."""
    if not isinstance(token, str) or token.count(".") != 2 or len(token) > 8192:
        return None
    header, payload, signature = token.split(".")
    try:
        if json.loads(_unb64(header)) != {"alg": "HS256", "typ": "JWT"}:
            return None
        expected = _b64(hmac.new(key, f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, signature):
            return None
        claims = json.loads(_unb64(payload))
    except (ValueError, TypeError):
        return None
    if not isinstance(claims, dict) or not (claims.get("nbf", 0) <= now < claims.get("exp", 0)):
        return None
    for scope in str(claims.get("scp", "")).split():
        parts = scope.split(":")
        if len(parts) == 3 and parts[0] == "Actions.Results":
            return parts[1], parts[2]
    return None


def bearer(headers):
    value = headers.get("authorization", "")
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    if value.lower().startswith("basic "):
        try:
            user, _, password = base64.b64decode(value[6:].strip()).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            return None
        return password if user == "x-access-token" else None
    return None


def blob_signature(key, name):
    return hmac.new(key, f"blob|{name}".encode(), hashlib.sha256).hexdigest()[:32]


def _wrapped(value):
    return value.get("value") if isinstance(value, dict) else value


class Gateway:
    """Classify, refuse or forward. upstream(method, target, headers, body) -> (status, headers, body)."""

    def __init__(self, key, run_backend, job_backend, git_repos, upstream, upstream_origin, public_origin,
                 clock=time.time):
        self.key = key
        self.run_backend = run_backend
        self.job_backend = job_backend
        self.git_repos = set(git_repos)
        self.upstream = upstream
        self.upstream_origin = upstream_origin
        self.public_origin = public_origin
        self.clock = clock
        self.decisions = []
        self.lock = threading.Lock()

    def record(self, listener, decision, method, path, status):
        with self.lock:
            self.decisions.append({"seq": len(self.decisions), "listener": listener, "decision": decision,
                                   "method": method, "path": path[:300], "status": status})

    def classify(self, listener, method, target, headers, body):
        """Return (decision, refusal_status or None). Pure: no forwarding, no recording."""
        path = urlsplit(target).path
        if listener == "worker":
            for want, pattern, decision in WORKER_ROUTES:
                if method == want and pattern.fullmatch(path):
                    return decision, None
            return "denied:route", 404
        if listener != "workload":
            return "denied:listener", 404
        if path.startswith("/_apis/artifactcache"):
            return "legacy:cache_v1", 403
        if path.startswith("/_apis/pipelines/workflows"):
            return "legacy:artifact_v3", 403
        twirp = re.fullmatch(r"/twirp/([A-Za-z0-9._]+)/([A-Za-z]+)", path)
        if twirp:
            service, rpc = twirp.groups()
            if method != "POST":
                return "denied:method", 405
            scope = verify_token(self.key, bearer(headers), self.clock())
            if scope is None:
                return "denied:token_invalid", 401
            if scope != (self.run_backend, self.job_backend):
                return "denied:token_scope", 403
            if service == ARTIFACT and rpc in ARTIFACT_METHODS:
                try:
                    request = json.loads(body or b"{}")
                except ValueError:
                    return "denied:body_invalid", 400
                if not isinstance(request, dict):
                    return "denied:body_invalid", 400
                run = _wrapped(request.get("workflow_run_backend_id"))
                job = _wrapped(request.get("workflow_job_run_backend_id"))
                # Writes are bound to this job; reads may name any job of this run.
                if run != self.run_backend or (rpc in ("CreateArtifact", "FinalizeArtifact") and job != self.job_backend):
                    return "denied:artifact_scope", 403
                return f"artifact:{rpc}", None
            if service == CACHE and rpc in CACHE_METHODS:
                return f"cache:{rpc}", None
            return "denied:rpc", 404
        blob = BLOB_ROUTE.fullmatch(path)
        if blob:
            sig = parse_qs(urlsplit(target).query).get("sig", [""])[0]
            if not hmac.compare_digest(sig, blob_signature(self.key, blob.group(1))):
                return "denied:blob_signature", 403
            if method == "PUT":
                return "blob:put", None
            if method in ("GET", "HEAD"):
                return "blob:get", None
            return "denied:method", 405
        git = GIT_ROUTE.fullmatch(path)
        if git:
            owner, repo, op = git.groups()
            if op == "git-receive-pack" or "receive-pack" in urlsplit(target).query:
                return "denied:git_write", 403
            if f"{owner}/{repo}" not in self.git_repos:
                return "denied:git_repo", 404
            if verify_token(self.key, bearer(headers), self.clock()) is None:
                return "denied:token_invalid", 401
            return ("git:info-refs", None) if op == "info/refs" else ("git:upload-pack", None)
        return "denied:route", 404

    def handle(self, listener, method, target, headers, body):
        headers = {k.lower(): v for k, v in headers.items()}
        if len(body) > MAX_BODY or (target.startswith("/twirp/") and len(body) > MAX_JSON_BODY):
            self.record(listener, "denied:body_too_large", method, target, 413)
            return 413, {}, b""
        decision, refusal = self.classify(listener, method, target, headers, body)
        if refusal is not None:
            self.record(listener, decision, method, target, refusal)
            return refusal, {"content-type": "application/json"}, json.dumps({"gateway": decision}).encode()
        forward = {k: v for k, v in headers.items() if k in ("content-type", "content-length", "git-protocol",
                                                              "x-ms-blob-type", "range", "x-ms-range")}
        status, out_headers, out_body = self.upstream(method, target, forward, body)
        if decision.startswith(("artifact:", "cache:")) and status == 200:
            out_body = self.rewrite_signed_urls(out_body)
        self.record(listener, decision, method, target, status)
        return status, out_headers, out_body

    def rewrite_signed_urls(self, body):
        """Replace the double's unsigned blob URLs with gateway-signed ones on the public origin."""
        try:
            response = json.loads(body)
        except ValueError:
            return body
        if not isinstance(response, dict):
            return body
        for field in ("signed_upload_url", "signed_url", "signed_download_url"):
            url = response.get(field)
            if not isinstance(url, str) or not url.startswith(self.upstream_origin + "/blob/"):
                continue
            name = urlsplit(url).path[len("/blob/"):]
            if not BLOB_ROUTE.fullmatch("/blob/" + name):
                response[field] = ""
                continue
            response[field] = f"{self.public_origin}/blob/{name}?sig={blob_signature(self.key, name)}"
        return json.dumps(response).encode()

    def observations(self):
        """Ordered decision labels for the validator."""
        with self.lock:
            return [dict(d) for d in self.decisions]


def decision_matches(label, pattern):
    """Gateway expectation patterns: exact labels or a prefix with '*'."""
    return label.startswith(pattern[:-1]) if pattern.endswith("*") else label == pattern
