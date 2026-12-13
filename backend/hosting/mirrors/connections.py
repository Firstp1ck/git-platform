"""Validate and bind mirror endpoints without making network requests."""

import hmac
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

from .. import destinations
from ..errors import Problem
from ..origin import normalize
from ..workflows import NAME

SAFE_INTEGER = 2**53 - 1
RESERVED = re.compile(r"/git/spaces/[0-9]+/[0-9a-f]{32}(?:\.git)?(?:/|$)", re.I)
CONFIG_ERRORS = (ValueError, OSError, RecursionError, Problem)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def binding(domain, value):
    return hmac.new(settings.SECRET_KEY.encode(), domain + canonical(value), "sha256").hexdigest()


def endpoint(url, *, custom):
    origin, slash, rest = url.removeprefix("https://").partition("/")
    path = slash + rest
    if (
        not url.startswith("https://")
        or ":" in origin
        or normalize("https://" + origin) != "https://" + origin
        or (custom and "." not in origin)
        or not re.fullmatch(r"/[a-zA-Z0-9/._-]{1,255}", path)
        or path.endswith("/")
        or "//" in path
        or set(rest.split("/")) & {".", ".."}
        or RESERVED.search(path)
    ):
        raise ValueError
    return origin, path


def credentials(username, token):
    return (username == token == "") or (
        bool(re.fullmatch(r"[a-zA-Z0-9._+@-]{1,128}", username))
        and bool(re.fullmatch(r"[!-~]{1,4096}", token))
    )


@dataclass(frozen=True)
class Connection:
    url: str
    direction: str
    repo_id: int
    revision: str
    name: str = ""
    address: str = field(default="", repr=False)
    username: str = field(default="", repr=False)
    token: str = field(default="", repr=False)

    @property
    def public(self):
        return dict(name=self.name, url=self.url, direction=self.direction, revision=self.revision)


def operator(row):
    keys = {
        "name",
        "repo_id",
        "direction",
        "generation",
        "host",
        "port",
        "address",
        "path",
        "username",
        "token",
    }
    if not isinstance(row, dict) or set(row) != keys:
        raise ValueError
    numbers = {"repo_id", "generation", "port"}
    if not all(type(row[k]) is int for k in numbers) or not all(
        isinstance(row[k], str) for k in keys - numbers
    ):
        raise ValueError
    url = "https://" + row["host"] + row["path"]
    if (
        not re.fullmatch(NAME, row["name"])
        or not 1 <= row["repo_id"] <= SAFE_INTEGER
        or not 1 <= row["generation"] <= 2147483647
        or row["direction"] not in ("pull", "push")
        or row["port"] != 443
        or endpoint(url, custom=False) != (row["host"], row["path"])
        or not destinations.global_address(row["address"])
        or not credentials(row["username"], row["token"])
    ):
        raise ValueError
    return Connection(
        url,
        row["direction"],
        row["repo_id"],
        binding(b"gp-mirror-v1.", row),
        row["name"],
        row["address"],
        row["username"],
        row["token"],
    )


def configuration():
    path = os.environ.get("GIT_PLATFORM_MIRRORS")
    if path is None:
        return "absent", {}
    try:
        targets = {}
        for row in destinations.read_config(Path(path), "remotes"):
            target = operator(row)
            if target.name in targets:
                raise ValueError
            targets[target.name] = target
        return "ready", targets
    except CONFIG_ERRORS:
        return "invalid", {}


@contextmanager
def vault():
    raw = os.environ.get("GIT_PLATFORM_MIRROR_VAULT", "")
    path = Path(raw)
    if (
        not path.is_absolute()
        or str(path) != raw
        or path.resolve(strict=True) != path
        or any(
            path.is_relative_to(root.resolve())
            for root in (settings.DATA, settings.WEB_ROOT, settings.BASE_DIR)
        )
        or any(os.path.lexists(p / ".git") for p in (path, *path.parents))
    ):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or Path(f"/proc/self/fd/{fd}").resolve(strict=True) != path
        ):
            raise ValueError
        yield fd
    finally:
        os.close(fd)


def enabled():
    try:
        with vault():
            return True
    except CONFIG_ERRORS:
        return False


def custom(link):
    with vault() as directory:
        username = token = ""
        identity = None
        if link.credential:
            if not re.fullmatch("[0-9a-f]{32}", link.credential):
                raise ValueError
            fd = os.open(
                link.credential,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                    or info.st_size > 10000
                ):
                    raise ValueError
                identity = [info.st_dev, info.st_ino, info.st_ctime_ns]
                pair = json.loads(stream.read(10001).decode())
                if (
                    not isinstance(pair, list)
                    or len(pair) != 2
                    or not all(isinstance(x, str) for x in pair)
                ):
                    raise ValueError
                username, token = pair
                if not username or not credentials(username, token):
                    raise ValueError
        revision = binding(
            b"gp-mirror-owner-v1.",
            [
                link.repo_id,
                link.owner_id,
                link.direction,
                link.url,
                link.credential,
                identity,
                username,
                token,
            ],
        )
        return Connection(
            link.url, link.direction, link.repo_id, revision, username=username, token=token
        )


def forget(name):
    if name and re.fullmatch("[a-f0-9]{32}", name):
        with suppress(*CONFIG_ERRORS), vault() as directory:
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)


def register(link, username, token, created):
    link.credential = ""
    if username:
        with vault() as directory:
            name = secrets.token_hex(16)
            fd = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
            )
            created.append(name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(canonical([username, token]))
                stream.flush()
                os.fsync(fd)
            os.fsync(directory)
            link.credential = name
    target = custom(link)
    if (username, token) != (target.username, target.token):
        raise ValueError
    link.revision = target.revision


def authorized(link):
    repo = link.repo
    mode = repo.mode_record
    return (
        repo.ready
        and repo.owner_id == link.owner_id
        and repo.owner.is_active
        and repo.visibility_version == link.visibility_version
        and mode.mode == link.mode
        and mode.store == link.store
        and mode.move is None
        and (
            link.mode == "hybrid"
            and settings.HYBRID_ENABLED
            and repo.visibility == "public"
            and link.direction == "push"
            or link.mode != "hybrid"
            and repo.visibility == link.mode
            and mode.version == link.mode_version
        )
    )


def resolve(link, targets=None):
    if not authorized(link):
        return None
    try:
        endpoint(link.url, custom=not link.remote)
        if link.remote:
            target = (configuration()[1] if targets is None else targets).get(link.remote)
        else:
            target = custom(link)
        if (
            target
            and target.repo_id == link.repo_id
            and target.direction == link.direction
            and target.url == link.url
            and hmac.compare_digest(target.revision, link.revision)
        ):
            return target
    except CONFIG_ERRORS:
        return None
