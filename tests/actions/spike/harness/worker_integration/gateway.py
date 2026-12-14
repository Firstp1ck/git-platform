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

Artifact authorization follows expected/transport-r3.json. A job writes
(CreateArtifact, FinalizeArtifact) only with its own run and job IDs. It
lists with its own IDs, and the listed artifacts are filtered to the jobs it
may read: the producer it needs in the same run. A signed URL for another
job's artifact is issued only for such a producer and only once the double
reports the artifact finalized. Anything for another run is refused.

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


def blob_signature(key, name, op):
    """Signature for one blob and one direction; a download URL cannot be replayed as an upload."""
    if op not in ("get", "put"):
        raise ValueError(op)
    return hmac.new(key, f"blob|{op}|{name}".encode(), hashlib.sha256).hexdigest()[:32]


class StateLookup:
    """Reads the double's state.json to answer whether an artifact is finalized; bounded and read-only."""

    LIMIT = 4 * 1024 * 1024

    def __init__(self, path):
        self.path = path

    def __call__(self, run, name):
        """The artifact name in run as the double would serve it, or None.

        The double's GetSignedArtifactURL returns the first finalized item with
        the name, so more than one finalized item is reported as ambiguous
        rather than guessing which one the double picks.
        """
        try:
            with open(self.path, "rb") as handle:
                data = handle.read(self.LIMIT + 1)
            state = json.loads(data) if len(data) <= self.LIMIT else {}
        except (OSError, ValueError):
            return None
        items = [item for item in (state.get("artifacts", []) if isinstance(state, dict) else [])
                 if isinstance(item, dict) and item.get("run") == run and item.get("name") == name]
        if not items:
            return None
        finalized = [item for item in items if item.get("finalized") is True]
        chosen = finalized[0] if finalized else items[-1]
        return {"job": chosen.get("job"), "finalized": bool(finalized), "ambiguous": len(finalized) > 1}


def origin_base(origin):
    """An origin without its trailing slash, the form every slash-prefixed route is appended to.

    The seed names its origins with a final slash (wseed.WORKLOAD_ORIGIN), as ACTIONS_RESULTS_URL takes
    them; appending "/blob/..." to that form gave "//blob/...", whose empty first component the pinned
    Azure blob client rejects as a container name. Only a bare scheme://host[:port] with an optional
    single trailing slash is accepted, so nothing else is silently trimmed.
    """
    base = origin[:-1] if isinstance(origin, str) and origin.endswith("/") else origin
    parts = urlsplit(base) if isinstance(base, str) else None
    if parts is None or parts.scheme not in ("http", "https") or not parts.netloc or \
            parts.path or parts.query or parts.fragment or base != f"{parts.scheme}://{parts.netloc}":
        raise ValueError(f"origin must be scheme://host[:port]: {origin!r}")
    return base


def _wrapped(value):
    return value.get("value") if isinstance(value, dict) else value


class Gateway:
    """Classify, refuse or forward. upstream(method, target, headers, body) -> (status, headers, body)."""

    def __init__(self, key, run_backend, job_backend, git_repos, upstream, upstream_origin, public_origin,
                 clock=time.time, readable_jobs=(), artifact_lookup=None, worker_origin=None):
        self.key = key
        self.run_backend = run_backend
        self.job_backend = job_backend
        self.git_repos = set(git_repos)
        self.upstream = upstream
        self.upstream_origin = origin_base(upstream_origin)
        self.public_origin = origin_base(public_origin)
        self.clock = clock
        self.readable_jobs = frozenset(readable_jobs)
        self.artifact_lookup = artifact_lookup or (lambda run, name: None)
        self.worker_origin = origin_base(worker_origin) if worker_origin else worker_origin
        self.decisions = []
        self.lock = threading.Lock()

    def record(self, listener, decision, method, target, status, **facts):
        # Query strings carry blob signatures; only the git service name is kept.
        parts = urlsplit(target)
        service = parse_qs(parts.query).get("service", [None])[0]
        path = parts.path + (f"?service={service}" if service in ("git-upload-pack", "git-receive-pack") else "")
        with self.lock:
            self.decisions.append({"seq": len(self.decisions), "listener": listener, "decision": decision,
                                   "method": method, "path": path[:300], "status": status, **facts})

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
                return self.artifact_decision(rpc, request)
            if service == CACHE and rpc in CACHE_METHODS:
                return f"cache:{rpc}", None
            return "denied:rpc", 404
        blob = BLOB_ROUTE.fullmatch(path)
        if blob:
            sig = parse_qs(urlsplit(target).query).get("sig", [""])[0]
            op = "put" if method == "PUT" else "get" if method in ("GET", "HEAD") else None
            if op is None:
                return "denied:method", 405
            if not hmac.compare_digest(sig, blob_signature(self.key, blob.group(1), op)):
                return "denied:blob_signature", 403
            return f"blob:{op}", None
        git = GIT_ROUTE.fullmatch(path)
        if git:
            owner, repo, op = git.groups()
            if op == "git-receive-pack" or "receive-pack" in urlsplit(target).query:
                return "denied:git_write", 403
            if f"{owner}/{repo}" not in self.git_repos:
                return "denied:git_repo", 404
            scope = verify_token(self.key, bearer(headers), self.clock())
            if scope is None:
                return "denied:token_invalid", 401
            if scope != (self.run_backend, self.job_backend):
                return "denied:token_scope", 403
            return ("git:info-refs", None) if op == "info/refs" else ("git:upload-pack", None)
        return "denied:route", 404

    def artifact_decision(self, rpc, request):
        run = _wrapped(request.get("workflow_run_backend_id"))
        job = _wrapped(request.get("workflow_job_run_backend_id"))
        if run != self.run_backend:
            return "denied:artifact_scope", 403
        if rpc in ("CreateArtifact", "FinalizeArtifact", "ListArtifacts"):
            if job != self.job_backend:
                return "denied:artifact_write_scope" if rpc != "ListArtifacts" else "denied:artifact_job_scope", 403
            return f"artifact:{rpc}", None
        if job != self.job_backend and job not in self.readable_jobs:
            return "denied:artifact_job_scope", 403
        name = _wrapped(request.get("name"))
        found = self.artifact_lookup(run, name)
        if found is not None and found.get("ambiguous"):
            return "denied:artifact_ambiguous", 409
        if found is None or found["job"] != job:
            return "denied:artifact_job_scope", 403
        if not found["finalized"]:
            return "denied:artifact_not_finalized", 403
        return f"artifact:{rpc}", None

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
        if decision == "artifact:ListArtifacts" and status == 200:
            out_body = self.filter_listing(out_body)
        if decision == "worker:resolve" and status == 200:
            out_body = self.rewrite_resolve(out_body)
        facts = transfer_facts(decision, target, body, status, out_body)
        if decision == "worker:completejob":
            # The Worker's job result is bound to these bytes; the claim is checked against them.
            facts["body_sha256"] = hashlib.sha256(body).hexdigest()
            try:
                conclusion = json.loads(body).get("conclusion")
            except (ValueError, AttributeError):
                conclusion = None
            facts["conclusion"] = conclusion if isinstance(conclusion, str) else None
        self.record(listener, decision, method, target, status, **facts)
        return status, out_headers, out_body

    def rewrite_signed_urls(self, body):
        """Replace the double's unsigned blob URLs with gateway-signed ones on the public origin."""
        try:
            response = json.loads(body)
        except ValueError:
            return body
        if not isinstance(response, dict):
            return body
        for field, op in (("signed_upload_url", "put"), ("signed_url", "get"), ("signed_download_url", "get"),
                          ("archive_location", "get")):
            url = response.get(field)
            if url is None:
                continue
            if not isinstance(url, str) or not url.startswith(self.upstream_origin + "/blob/"):
                # Only the double's own blob URLs are re-signed; nothing else may reach the workload.
                response[field] = ""
                continue
            name = urlsplit(url).path[len("/blob/"):]
            if not BLOB_ROUTE.fullmatch("/blob/" + name):
                response[field] = ""
                continue
            response[field] = f"{self.public_origin}/blob/{name}?sig={blob_signature(self.key, name, op)}"
        return json.dumps(response).encode()

    def filter_listing(self, body):
        """Keep only this job's own artifacts and those of a producer it needs."""
        try:
            response = json.loads(body)
        except ValueError:
            return b'{"artifacts": []}'
        allowed = self.readable_jobs | {self.job_backend}
        items = response.get("artifacts", []) if isinstance(response, dict) else []
        kept = [a for a in items if isinstance(a, dict) and a.get("workflow_run_backend_id") == self.run_backend
                and a.get("workflow_job_run_backend_id") in allowed]
        return json.dumps({"artifacts": kept}).encode()

    def rewrite_resolve(self, body):
        """Point the action tarball URLs the double returns at the Worker listener; drop anything else."""
        try:
            response = json.loads(body)
        except ValueError:
            return b'{"actions": {}}'
        actions = response.get("actions", {}) if isinstance(response, dict) else {}
        for info in actions.values() if isinstance(actions, dict) else []:
            if not isinstance(info, dict):
                continue
            for field in ("tar_url", "zip_url"):
                url = info.get(field)
                if isinstance(url, str) and url.startswith(self.upstream_origin + "/actions-tarball/") and \
                        self.worker_origin:
                    info[field] = self.worker_origin + url[len(self.upstream_origin):]
                else:
                    info[field] = ""
        return json.dumps({"actions": actions if isinstance(actions, dict) else {}}).encode()

    def observations(self):
        """Ordered decision labels for the validator."""
        with self.lock:
            return [dict(d) for d in self.decisions]


def _present(request, field):
    return isinstance(request, dict) and request.get(field) is not None


def transfer_facts(decision, target, body, status, out_body):
    """Sanitised facts about one forwarded transfer for the validator: never a token, URL signature or payload.

    Twirp requests record which optional fields were present and the size,
    hash, cache key digest and version the client sent; blob transfers record
    the blob name, the Azure operation and the byte count and SHA-256 of the
    body that crossed the gateway (request body for PUT, response body for
    GET; a HEAD carries none).
    """
    facts = {}
    if decision.startswith(("artifact:", "cache:")):
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            request = {}
        try:
            response = json.loads(out_body or b"{}") if status == 200 else {}
        except ValueError:
            response = {}
        rpc = decision.split(":", 1)[1]
        if rpc == "ListArtifacts":
            facts["fields"] = sorted(f for f in ("name_filter", "id_filter", "latest") if _present(request, f))
            items = response.get("artifacts") if isinstance(response, dict) else None
            facts["listed"] = len(items) if isinstance(items, list) else None
        elif rpc == "FinalizeArtifact":
            facts["size"] = _wrapped(request.get("size")) if isinstance(request, dict) else None
            facts["hash"] = _wrapped(request.get("hash")) if isinstance(request, dict) else None
        elif rpc == "GetSignedArtifactURL":
            facts["url_issued"] = bool(isinstance(response, dict) and response.get("signed_url"))
        elif decision.startswith("cache:") and isinstance(request, dict):
            key = request.get("key")
            facts["key_sha256"] = hashlib.sha256(key.encode()).hexdigest() if isinstance(key, str) else None
            facts["version"] = request.get("version") if isinstance(request.get("version"), str) else None
            if rpc == "GetCacheEntryDownloadURL":
                keys = request.get("restore_keys")
                facts["restore_keys"] = len(keys) if isinstance(keys, list) else None
                facts["hit"] = bool(isinstance(response, dict) and response.get("signed_download_url"))
            elif rpc == "FinalizeCacheEntryUpload":
                size = request.get("size_bytes")
                facts["size"] = size if isinstance(size, (int, str)) and not isinstance(size, bool) else None
    elif decision.startswith("blob:"):
        comp = parse_qs(urlsplit(target).query).get("comp", [None])[0]
        payload = body if decision == "blob:put" else out_body
        route = BLOB_ROUTE.fullmatch(urlsplit(target).path)
        facts.update(blob=route.group(1) if route else None,
                     comp=comp if comp in ("block", "blocklist") else None, bytes=len(payload or b""),
                     sha256=hashlib.sha256(payload or b"").hexdigest())
    return facts


def decision_matches(label, pattern):
    """Gateway expectation patterns: exact labels or a prefix with '*'."""
    return label.startswith(pattern[:-1]) if pattern.endswith("*") else label == pattern
