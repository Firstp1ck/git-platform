"""Operator-only receiver configuration. Expose only the approval fields to owners."""

import hmac
import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

from .api import unique_fields
from .errors import Problem
from .origin import normalize
from .workflows import NAME

MAX_BYTES = 64 * 1024
MAX_TARGETS = 32


@dataclass(frozen=True)
class Destination:
    name: str
    generation: int
    host: str
    revision: str
    address: str = field(repr=False)
    path: str = field(repr=False)
    key: bytes = field(repr=False)

    @property
    def approval(self):
        return dict(
            name=self.name,
            generation=self.generation,
            origin="https://" + self.host,
            revision=self.revision,
        )

    def matches(self, hook):
        return all(getattr(hook, key) == value for key, value in self.approval.items())


def global_address(address):
    ip = ipaddress.ip_address(address)
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not (ip.version == 6 and (ip.is_site_local or ip.ipv4_mapped is not None))
        and "%" not in address
    )


def parse(row):
    if not isinstance(row, dict) or set(row) != {
        "name",
        "generation",
        "host",
        "port",
        "address",
        "path",
        "key",
    }:
        raise ValueError
    name, generation, host, port, address, path, key = (
        row[k] for k in ("name", "generation", "host", "port", "address", "path", "key")
    )
    if not all(isinstance(v, str) for v in (name, host, address, path, key)):
        raise ValueError
    if (
        not re.fullmatch(NAME, name)
        or type(generation) is not int
        or not 1 <= generation <= 2147483647
        or type(port) is not int
        or port != 443
        or normalize("https://" + host) != "https://" + host
        or ":" in host
        or not global_address(address)
        or not re.fullmatch(r"/[a-zA-Z0-9/._-]{0,255}", path)
        or "//" in path
        or set(path.split("/")) & {".", ".."}
        or not re.fullmatch("[a-f0-9]{64}", key)
    ):
        raise ValueError
    encoded = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    revision = hmac.new(
        settings.SECRET_KEY.encode(), b"gp-destination-v1." + encoded, "sha256"
    ).hexdigest()
    return Destination(name, generation, host, revision, address, path, bytes.fromhex(key))


def read_config(path, key):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError
    if any(path.is_relative_to(root.resolve()) for root in (settings.DATA, settings.WEB_ROOT)):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > MAX_BYTES
            or Path(f"/proc/self/fd/{fd}").resolve(strict=True) != path
        ):
            raise ValueError
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw.decode(), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or set(data) != {key}:
        raise ValueError
    rows = data[key]
    if not isinstance(rows, list) or len(rows) > MAX_TARGETS:
        raise ValueError
    return rows


def read(path):
    rows = read_config(path, "destinations")
    targets = {}
    keys = set()
    for row in rows:
        target = parse(row)
        if target.name in targets or target.key in keys:
            raise ValueError
        keys.add(target.key)
        targets[target.name] = target
    return targets


def configuration():
    path = os.environ.get("GIT_PLATFORM_DESTINATIONS")
    if path is None:
        return "absent", {}
    try:
        return "ready", read(Path(path))
    except (ValueError, OSError, RecursionError, Problem):
        return "invalid", {}
