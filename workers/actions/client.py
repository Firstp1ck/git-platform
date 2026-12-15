"""Authenticated control-plane HTTP client with bounded retries and idempotent message IDs."""

import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

MAX_TRANSPORT_RETRIES = 2
RETRY_BACKOFF_SECONDS = 0.25


class ControlPlaneError(Exception):
    def __init__(self, status, code, detail):
        super().__init__(f"HTTP {status} ({code}): {detail}")
        self.status = status
        self.code = code
        self.detail = detail


class SupervisorClient:
    """Bearer-authenticated HTTP client for /api/v1/actions/supervisor/*."""

    def __init__(self, base_url, token, *, timeout_seconds=10.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_seconds = float(timeout_seconds)
        self.opener = build_opener(ProxyHandler({}))

    def post(self, path, payload, *, retries=MAX_TRANSPORT_RETRIES, lease_deadline=None):
        url = self.base_url + path
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        attempt = 0
        while True:
            timeout = self.timeout_seconds
            if lease_deadline is not None:
                left = lease_deadline - time.monotonic()
                if left <= 0.1:
                    raise TimeoutError("Lease deadline expired before transport retry")
                timeout = min(timeout, left)
            req = Request(url, data=body, headers=headers, method="POST")
            try:
                with self.opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except HTTPError as err:
                raw = err.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {"code": "http_error", "detail": raw[:200]}
                if err.code >= 500 and attempt < retries:
                    attempt += 1
                    time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise ControlPlaneError(
                    err.code,
                    parsed.get("code") or "http_error",
                    parsed.get("detail") or str(err),
                ) from None
            except (URLError, TimeoutError, OSError):
                if attempt < retries:
                    attempt += 1
                    time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise

    def poll(self, *, machine_id, scope_id, image_digest, protocol_version, enforcement):
        return self.post(
            "/api/v1/actions/supervisor/poll",
            {
                "machine_id": machine_id,
                "scope_id": scope_id,
                "image_digest": image_digest,
                "protocol_version": protocol_version,
                "enforcement": enforcement,
            },
            retries=0,
        )

    def request_permit(self, claim_id, *, message_id, lease_deadline=None):
        return self.post(
            f"/api/v1/actions/supervisor/claims/{claim_id}/permit",
            {"message_id": message_id},
            retries=MAX_TRANSPORT_RETRIES,
            lease_deadline=lease_deadline,
        )

    def heartbeat(self, claim_id, *, message_id, lease_deadline=None):
        return self.post(
            f"/api/v1/actions/supervisor/claims/{claim_id}/heartbeat",
            {"message_id": message_id},
            retries=1,
            lease_deadline=lease_deadline,
        )

    def observe(
        self,
        claim_id,
        *,
        sequence,
        message_id,
        kind,
        job_digest,
        machine_id,
        scope_id,
        payload,
        lease_deadline=None,
    ):
        return self.post(
            f"/api/v1/actions/supervisor/claims/{claim_id}/observe",
            {
                "sequence": sequence,
                "message_id": message_id,
                "kind": kind,
                "job_digest": job_digest,
                "machine_id": machine_id,
                "scope_id": scope_id,
                "payload": payload,
            },
            retries=MAX_TRANSPORT_RETRIES,
            lease_deadline=lease_deadline,
        )
