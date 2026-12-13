"""Smart HTTP v0 over a single pinned origin. Git never sees an endpoint or secret."""

import base64
import http.client
import io
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass

from ..destinations import global_address
from ..errors import GIT_LIMIT, LIST_LIMIT, Limit
from ..receiver import remaining, trust
from . import connections, refs
from .refs import Stop

LISTING = 1024**2
UPLOAD = "git-upload-pack"
RECEIVE = "git-receive-pack"
ACK_SIZE = len(b"0031ACK " + b"0" * 40 + b"\n")


def lookup(host, deadline):
    # getaddrinfo has no timeout. Give it a disposable interpreter, no installation
    # environment, and no access to locks held by the worker.
    script = """
import socket, sys
rows=socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)
if len(rows)>1024: sys.exit(1)
for row in rows: print(row[4][0])
"""
    try:
        return (
            subprocess.run(
                [sys.executable, "-I", "-S", "-c", script, host + "."],
                env={"PATH": os.defpath},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=min(10, remaining(deadline)),
                start_new_session=True,
            )
            .stdout.decode("ascii")
            .splitlines()
        )
    except subprocess.SubprocessError:
        raise Stop("remote_error") from None


def pin(target, deadline):
    host, _ = connections.endpoint(target.url, custom=not target.name)
    addresses = [target.address] if target.name else lookup(host, deadline)
    if not addresses or not all(global_address(ip) for ip in addresses):
        raise Stop("remote_error")
    return addresses[0]


class Reader(io.RawIOBase):
    """Recheck the absolute deadline even on a slow, continuously readable socket."""

    def __init__(self, stream, deadline, limit):
        self.stream = stream
        self.deadline = deadline
        self.left = limit + LISTING

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, buffer):
        self.stream.settimeout(remaining(self.deadline))
        count = self.stream.recv_into(buffer)
        self.left -= count
        if self.left < 0:
            raise Limit()
        return count


def packet(payload):
    return f"{len(payload) + 4:04x}".encode() + payload


def packets(body):
    stream = io.BytesIO(body)
    while True:
        size = stream.read(4)
        if not size:
            break
        if not re.fullmatch(b"[0-9a-f]{4}", size):
            raise Stop("remote_error")
        length = int(size, 16)
        if not length:
            yield None
            continue
        if not 4 < length <= 65520:
            raise Stop("remote_error")
        line = stream.read(length - 4)
        if len(line) != length - 4:
            raise Stop("remote_error")
        yield line.removesuffix(b"\n")


@dataclass(frozen=True)
class Listing:
    tips: dict
    capabilities: set
    default: str | None


def parse(body, service):
    lines = iter(packets(body))
    if next(lines, b"") != b"# service=" + service.encode() or next(lines, b"") is not None:
        raise Stop("remote_error")
    tips = {}
    capabilities = set()
    seen = set()
    default = None
    for index, line in enumerate(lines):
        if line is None:
            if next(lines, False) is not False:
                raise Stop("remote_error")
            return Listing(tips, capabilities, default)
        entry, sep, options = line.partition(b"\0")
        if sep:
            if index:
                raise Stop("remote_error")
            capabilities = set(options.decode().split())
            for cap in capabilities:
                if cap.startswith("object-format=") and cap != "object-format=sha1":
                    raise Stop("remote_error")
                if cap.startswith("symref=HEAD:"):
                    if default is not None:
                        raise Stop("remote_error")
                    default = cap.removeprefix("symref=HEAD:")
                    if not default.startswith(refs.HEADS) or not refs.valid(default):
                        raise Stop("remote_error")
        oid, _, name = entry.decode().partition(" ")
        if not re.fullmatch("[0-9a-f]{40}", oid) or not name:
            raise Stop("remote_error")
        if name == "capabilities^{}" and oid == refs.ZERO and not index:
            continue
        if oid == refs.ZERO or name in seen:
            raise Stop("remote_error")
        seen.add(name)
        if name == "HEAD" or name == ".have":
            continue
        if name.endswith("^{}"):
            if name[:-3] not in seen:
                raise Stop("remote_error")
            continue
        if not name.startswith("refs/") or not refs.valid(name):
            raise Stop("remote_error")
        if name.startswith((refs.HEADS, refs.TAGS)):
            refs.validate(name)
            tips[name] = oid
            if len(tips) > LIST_LIMIT:
                raise Limit()
    raise Stop("remote_error")


class Peer:
    def __init__(self, resolve, deadline):
        self.resolve = resolve
        self.target = resolve()
        self.admitted = False
        self.deadline = deadline
        self.address = pin(self.target, deadline)
        self.context = trust()

    def request(self, service, body=None):
        if not self.admitted and self.resolve() != self.target:
            raise Stop("unavailable")
        host, path = connections.endpoint(self.target.url, custom=not self.target.name)
        if service not in (UPLOAD, RECEIVE):
            raise ValueError
        headers = [f"Host: {host}", "Connection: close"]
        if self.target.username:
            raw = (self.target.username + ":" + self.target.token).encode()
            headers.append("Authorization: Basic " + base64.b64encode(raw).decode())
        if body is None:
            query = f"GET {path}/info/refs?service={service}"
            expected = f"application/x-{service}-advertisement"
            limit = LISTING
        else:
            query = f"POST {path}/{service}"
            headers.extend(
                [f"Content-Type: application/x-{service}-request", f"Content-Length: {len(body)}"]
            )
            expected = f"application/x-{service}-result"
            limit = GIT_LIMIT + ACK_SIZE if service == UPLOAD else LISTING
        request = "\r\n".join([query + " HTTP/1.1", *headers, "", ""]).encode()
        family = socket.AF_INET6 if ":" in self.address else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(remaining(self.deadline))
            raw.connect((self.address, 443))
            raw.settimeout(remaining(self.deadline))
            with self.context.wrap_socket(raw, server_hostname=host) as stream:
                stream.settimeout(remaining(self.deadline))
                stream.sendall(request)
                if body:
                    stream.settimeout(remaining(self.deadline))
                    stream.sendall(body)
                with http.client.HTTPResponse(Reader(stream, self.deadline, limit)) as response:
                    response.begin()
                    if (
                        response.status != 200
                        or response.getheader("Content-Type") != expected
                        or response.getheader("Content-Encoding") is not None
                    ):
                        raise Stop("remote_error")
                    if response.length is not None and response.length > limit:
                        raise Limit()
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise Limit()
                    if response.length:
                        raise Stop("remote_error")
                    return data

    def listing(self, service=UPLOAD):
        return parse(self.request(service), service)

    def fetch(self, selected, bases=()):
        wants = sorted(set(selected.values()))
        body = b"".join(packet(f"want {oid}\n".encode()) for oid in wants)
        have = b"".join(packet(f"have {oid}\n".encode()) for oid in bases)
        response = self.request(UPLOAD, body + b"0000" + have + packet(b"done\n"))
        # Without multi_ack the peer names one common commit or reports no match.
        if response.startswith(b"0008NAK\n"):
            offset = 8
        elif match := re.match(rb"0031ACK ([0-9a-f]{40})\n", response):
            if match[1].decode() not in bases:
                raise Stop("remote_error")
            offset = match.end()
        else:
            raise Stop("remote_error")
        if not response.startswith(b"PACK", offset):
            raise Stop("remote_error")
        if len(response) - offset > GIT_LIMIT:
            raise Limit()
        return response[offset:]

    def push(self, changes, pack):
        capabilities = b"report-status" + (b" atomic" if len(changes) > 1 else b"")
        commands = []
        for change in changes:
            old, new = change["before"] or refs.ZERO, change["after"] or refs.ZERO
            command = f"{old} {new} {change['ref']}".encode()
            if not commands:
                command += b"\0" + capabilities
            commands.append(packet(command))
        result = self.request(RECEIVE, b"".join(commands) + b"0000" + pack)
        expected = [b"unpack ok", *(b"ok " + c["ref"].encode() for c in changes), None]
        return list(packets(result)) == expected


def check_push(listing, changes):
    needed = {"report-status"}
    if len(changes) > 1:
        needed.add("atomic")
    if any(not c["after"] for c in changes):
        needed.add("delete-refs")
    if changes and not needed <= listing.capabilities:
        raise Stop("unavailable", changes)
