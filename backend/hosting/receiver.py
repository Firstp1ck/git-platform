"""One pinned HTTPS exchange. No resolver, redirects, proxies or response storage.

`send` POSTs a signed body and reads only the status. A deployment request to a destination that
opted in to deployment proofs (M7f3) carries its proof in one `X-GP-Deployment-Proof` header
beside the HMAC; webhook deliveries and ledger queries never do. `query` GETs a signed ledger entry
(deployment receivers, M7f2) and reads at most QUERY_BODY_LIMIT bytes of a 200 response body,
which the caller parses and discards.
"""

import hmac
import re
import socket
import ssl
import time

ATTEMPT_SECONDS = 10
HEADER_LIMIT = 32 * 1024
QUERY_BODY_LIMIT = 1024
PROOF_HEADER = "X-GP-Deployment-Proof"
COMPACT_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")


def signed_headers(key, delivery, body, timestamp):
    signed = f"{timestamp}.{delivery}.".encode("ascii") + body
    return {
        "X-GP-Delivery": str(delivery),
        "X-GP-Time": str(timestamp),
        "X-GP-Signature": "sha256=" + hmac.new(key, signed, "sha256").hexdigest(),
    }


def _message(method, target, path, delivery, body, proof=None):
    if proof is not None and not COMPACT_JWT.match(proof):
        # Never let a malformed value split or add a header line.
        raise ValueError("malformed deployment proof")
    headers = {
        "Host": target.host,
        **({"Content-Type": "application/json"} if method == "POST" else {}),
        "Content-Length": str(len(body)),
        "Connection": "close",
        **signed_headers(target.key, delivery, body, int(time.time())),
        **({PROOF_HEADER: proof} if proof is not None else {}),
    }
    lines = [
        f"{method} {path} HTTP/1.1",
        *(f"{key}: {value}" for key, value in headers.items()),
        "",
        "",
    ]
    return "\r\n".join(lines).encode("ascii") + body


def request(target, row):
    # Webhook delivery rows have no proof; a deployment `Outgoing` holds one only when opted in.
    proof = getattr(row, "proof", None)
    return _message("POST", target, target.path, row.delivery, row.body.encode(), proof)


def query_request(target, delivery):
    """A signed GET of `{path}/{delivery}`: the same HMAC over an empty body."""
    return _message("GET", target, f"{target.path.rstrip('/')}/{int(delivery)}", delivery, b"")


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _head(stream, deadline):
    """Read the final status line and headers. Returns (status, headers, bytes read past them),
    with header names in lower case. Raises OSError for anything malformed or oversized."""
    buffer = bytearray()
    left = HEADER_LIMIT
    while True:
        end = buffer.find(b"\r\n\r\n")
        if end < 0:
            if not left:
                raise OSError
            stream.settimeout(remaining(deadline))
            block = stream.recv(min(4096, left))
            if not block:
                raise OSError
            left -= len(block)
            buffer.extend(block)
            continue
        status, *headers = buffer[:end].split(b"\r\n")
        match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", status)
        if not match or any(
            not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9a-zA-Z-]+:[^\x00-\x08\x0a-\x1f\x7f]*", line)
            for line in headers
        ):
            raise OSError
        code = int(match[1])
        if code >= 200:
            fields = {}
            for line in headers:
                name, value = line.split(b":", 1)
                fields.setdefault(name.lower().decode("ascii"), []).append(value.strip())
            return code, fields, bytes(buffer[end + 4 :])
        if code == 101:
            raise OSError
        del buffer[: end + 4]


def response(stream, deadline):
    return _head(stream, deadline)[0]


def _body(stream, deadline, fields, start):
    """The response body when it declares one exact Content-Length within QUERY_BODY_LIMIT and
    no transfer coding, else None. A body that ends early raises OSError."""
    lengths = fields.get("content-length", [])
    if "transfer-encoding" in fields or len(lengths) != 1 or not re.fullmatch(rb"[0-9]{1,4}", lengths[0]):
        return None
    size = int(lengths[0])
    if size > QUERY_BODY_LIMIT or len(start) > size:
        return None
    body = bytearray(start)
    while len(body) < size:
        stream.settimeout(remaining(deadline))
        block = stream.recv(size - len(body))
        if not block:
            raise OSError
        body.extend(block)
    return bytes(body)


def query_response(stream, deadline):
    """(status, body): the body only for a 200 that declares an acceptable length, else None."""
    code, fields, start = _head(stream, deadline)
    if code != 200:
        return code, None
    return code, _body(stream, deadline, fields, start)


def trust():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def _exchange(target, message, read):
    deadline = time.monotonic() + ATTEMPT_SECONDS
    context = trust()
    family = socket.AF_INET6 if ":" in target.address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(remaining(deadline))
        raw.connect((target.address, 443))
        raw.settimeout(remaining(deadline))
        with context.wrap_socket(raw, server_hostname=target.host) as stream:
            stream.settimeout(remaining(deadline))
            stream.sendall(message)
            return read(stream, deadline)


def send(target, row):
    return _exchange(target, request(target, row), response)


def query(target, delivery):
    """Ask the receiver for its ledger entry of `delivery`. Returns (status, body or None)."""
    return _exchange(target, query_request(target, delivery), query_response)
