"""Operator receiver configuration and the approval and manifest fields visible to owners."""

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
from .models import EVENTS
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
    manifest: dict | None = None

    @property
    def approval(self):
        return dict(
            name=self.name,
            generation=self.generation,
            origin="https://" + self.host,
            revision=self.revision,
        )

    @property
    def metadata(self):
        return dict(name=self.name, revision=self.revision, manifest=self.manifest)

    @property
    def allowed_events(self):
        return self.manifest["allowedEvents"] if self.manifest else EVENTS

    def matches(self, hook, event=None):
        return (
            all(getattr(hook, key) == value for key, value in self.approval.items())
            and set(hook.events).issubset(self.allowed_events)
            and (event is None or event in hook.events)
        )


def global_address(address):
    ip = ipaddress.ip_address(address)
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not (ip.version == 6 and (ip.is_site_local or ip.ipv4_mapped is not None))
        and "%" not in address
    )


def simple_path(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"/[a-zA-Z0-9/._-]{0,255}", value)
        and "//" not in value
        and not set(value.split("/")) & {".", ".."}
    )


def validate_manifest(data, delivery_path):
    required = {"manifestVersion", "title", "description", "version", "allowedEvents"}
    if not isinstance(data, dict) or data.keys() - {"helpPath"} != required:
        raise ValueError
    if type(data["manifestVersion"]) is not int or data["manifestVersion"] != 1:
        raise ValueError
    for field, limit in (("title", 80), ("description", 500), ("version", 32)):
        value = data[field]
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > limit
            or not value.isprintable()
        ):
            raise ValueError
    events = data["allowedEvents"]
    if (
        not isinstance(events, list)
        or not 1 <= len(events) <= len(EVENTS)
        or any(event not in EVENTS for event in events)
        or len(set(events)) != len(events)
    ):
        raise ValueError
    if "helpPath" in data and (
        not simple_path(data["helpPath"]) or data["helpPath"] == delivery_path
    ):
        raise ValueError


def parse(row):
    required = {"name", "generation", "host", "port", "address", "path", "key"}
    if not isinstance(row, dict) or row.keys() - {"manifest"} != required:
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
        or not simple_path(path)
        or not re.fullmatch("[a-f0-9]{64}", key)
    ):
        raise ValueError
    if "manifest" in row:
        validate_manifest(row["manifest"], path)
    encoded = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    revision = hmac.new(
        settings.SECRET_KEY.encode(), b"gp-destination-v1." + encoded, "sha256"
    ).hexdigest()
    return Destination(
        name, generation, host, revision, address, path, bytes.fromhex(key), row.get("manifest")
    )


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


def configuration(path=None):
    if path is None:
        path = os.environ.get("GIT_PLATFORM_DESTINATIONS")
    if path is None:
        return "absent", {}
    try:
        return "ready", read(Path(path))
    except (ValueError, OSError, RecursionError, Problem):
        return "invalid", {}
