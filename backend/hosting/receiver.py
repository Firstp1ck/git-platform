"""One pinned HTTPS POST. No resolver, redirects, proxies or response storage."""

import hmac
import re
import socket
import ssl
import time

ATTEMPT_SECONDS = 10
HEADER_LIMIT = 32 * 1024


def signed_headers(key, delivery, body, timestamp):
    signed = f"{timestamp}.{delivery}.".encode("ascii") + body
    return {
        "X-GP-Delivery": str(delivery),
        "X-GP-Time": str(timestamp),
        "X-GP-Signature": "sha256=" + hmac.new(key, signed, "sha256").hexdigest(),
    }


def request(target, row):
    body = row.body.encode()
    headers = {
        "Host": target.host,
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
        **signed_headers(target.key, row.delivery, body, int(time.time())),
    }
    lines = [
        f"POST {target.path} HTTP/1.1",
        *(f"{key}: {value}" for key, value in headers.items()),
        "",
        "",
    ]
    return "\r\n".join(lines).encode("ascii") + body


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def response(stream, deadline):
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
            return code
        if code == 101:
            raise OSError
        del buffer[: end + 4]


def trust():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def send(target, row):
    deadline = time.monotonic() + ATTEMPT_SECONDS
    context = trust()
    family = socket.AF_INET6 if ":" in target.address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(remaining(deadline))
        raw.connect((target.address, 443))
        raw.settimeout(remaining(deadline))
        with context.wrap_socket(raw, server_hostname=target.host) as stream:
            stream.settimeout(remaining(deadline))
            stream.sendall(request(target, row))
            return response(stream, deadline)
