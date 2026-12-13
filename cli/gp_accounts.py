"""Local selectors, worktree bindings and ordinary bearer credentials."""

import importlib
import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager

from gp_http import Client, strict_json
from gp_response import dns_host, slug
from gp_transfer import UsageError

_CLI_DIR = os.path.dirname(os.path.abspath(__file__))


def _worktree(*args, **kwargs):
    added = _CLI_DIR not in sys.path
    if added:
        sys.path.insert(0, _CLI_DIR)
    try:
        module = importlib.import_module("gp_git")
    finally:
        if added and _CLI_DIR in sys.path:
            sys.path.remove(_CLI_DIR)
    return module.worktree(*args, **kwargs)


FILE = "accounts.json"
LIMIT = 256 * 1024
URL = "GIT_PLATFORM_URL"
HTTPS = "GIT_PLATFORM_HTTPS_ORIGIN"
SPACE_TOKEN = re.compile(r"spc_[A-Za-z0-9_-]{43}")


def normalize(origin, *, https):
    if https:
        match = re.fullmatch(r"https://([A-Za-z0-9.-]{1,253})(?::([1-9][0-9]{0,4}))?", origin)
        if not match or not dns_host(match[1]) or int(match[2] or 443) > 65535:
            raise UsageError(
                "GIT_PLATFORM_HTTPS_ORIGIN must be https://HOST[:PORT] with a DNS name."
            )
        port = f":{match[2]}" if match[2] not in (None, "443") else ""
        return f"https://{match[1].lower()}{port}"
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", origin)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise UsageError("GIT_PLATFORM_URL must be http://127.0.0.1:PORT (1-65535).")
    return f"http://127.0.0.1:{int(match[1])}"


def configured_origin():
    if HTTPS in os.environ:
        if URL in os.environ:
            raise UsageError("Set only one of GIT_PLATFORM_URL and GIT_PLATFORM_HTTPS_ORIGIN.")
        return normalize(os.environ[HTTPS], https=True)
    return normalize(os.environ.get(URL, "http://127.0.0.1:8000"), https=False)


def selector(name):
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", name):
        raise UsageError("Use an account name matching [A-Z][A-Z0-9_]{0,31}.")
    return name


def absolute(path):
    return (
        path.startswith("/")
        and not path.startswith("//")
        and "\0" not in path
        and os.path.normpath(path) == path
        and not re.search(r"[\ud800-\udfff]", path)
    )


def validate(document):
    try:
        if not (
            isinstance(document, dict)
            and document.keys() == {"version", "accounts", "bindings"}
            and type(document["version"]) is int
            and document["version"] == 1
            and isinstance(document["accounts"], dict)
            and isinstance(document["bindings"], dict)
        ):
            raise ValueError
        for key, entry in document["accounts"].items():
            selector(key)
            if not (
                isinstance(entry, dict)
                and entry.keys() == {"origin", "user"}
                and slug(entry["user"])
                and isinstance(entry["origin"], str)
            ):
                raise ValueError
            origin = entry["origin"]
            if normalize(origin, https=origin.startswith("https://")) != origin:
                raise ValueError
        for path, key in document["bindings"].items():
            if not absolute(path) or key not in document["accounts"]:
                raise ValueError
    except (ValueError, TypeError, UsageError) as error:
        raise UsageError(
            "Invalid account configuration. Check accounts.json before editing."
        ) from error


def check(info, mode=None):
    if info.st_uid != os.getuid() or (
        stat.S_IMODE(info.st_mode) != mode if mode else info.st_mode & 0o022
    ):
        raise UsageError(
            "Check ownership and permissions of HOME, .config, git-platform (0700) and accounts.json (0600)."
        )


@contextmanager
def directory(*, create=False):
    home = os.environ.get("HOME")
    if home is None and not create:
        yield None
        return
    if not home or not absolute(home):
        raise UsageError("Set HOME to a canonical absolute directory.")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    current = None
    try:
        try:
            current = os.open(home, flags)
            check(os.fstat(current))
            for name in (".config", "git-platform"):
                if create:
                    try:
                        os.mkdir(name, 0o700, dir_fd=current)
                    except FileExistsError:
                        pass
                try:
                    child = os.open(name, flags, dir_fd=current)
                except FileNotFoundError:
                    if create:
                        raise
                    os.close(current)
                    current = None
                    break
                os.close(current)
                current = child
                check(os.fstat(current), 0o700 if name == "git-platform" else None)
        except OSError as error:
            raise UsageError(
                "Cannot open private account directory. Check HOME and avoid symlinks."
            ) from error
        yield current
    finally:
        if current is not None:
            os.close(current)


def read(directory_fd):
    empty = dict(version=1, accounts={}, bindings={})
    if directory_fd is None:
        return empty, None
    try:
        info = os.stat(FILE, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return empty, None
    check(info, 0o600)
    if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
        raise UsageError("Use a regular accounts.json file of at most 256 KiB.")
    flags = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY
    try:
        with os.fdopen(os.open(FILE, flags, dir_fd=directory_fd), "rb") as source:
            if os.fstat(source.fileno()) != info:
                raise UsageError("Account configuration changed. Try again.")
            raw = source.read(LIMIT + 1)
        if len(raw) != info.st_size:
            raise ValueError
        document = strict_json(raw.decode("utf-8"))
    except (ValueError, RecursionError, OSError) as error:
        raise UsageError("Cannot read accounts.json. Check the private file and JSON.") from error
    validate(document)
    return document, (info.st_ino, info.st_ctime_ns, raw)


def load():
    with directory() as fd:
        return read(fd)


def save(document, snapshot):
    import fcntl
    import secrets

    validate(document)
    raw = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(raw) > LIMIT:
        raise UsageError("Account configuration would exceed 256 KiB.")
    with directory(create=True) as fd:
        end = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= end:
                    raise UsageError("Account configuration is locked. Try again.") from error
                time.sleep(0.025)
        if read(fd)[1] != snapshot:
            raise UsageError("Account configuration changed. Try again.")
        temporary = ".accounts-" + secrets.token_hex(16)
        output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(output, "wb") as stream:
                os.fchmod(output, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(output)
            # Refuse a replacement of the directory or file by a non-cooperating writer.
            with directory() as current:
                if (
                    current is None
                    or not os.path.samestat(os.fstat(fd), os.fstat(current))
                    or read(current)[1] != snapshot
                ):
                    raise UsageError("Account configuration changed. Try again.")
            os.replace(temporary, FILE, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass


def package_credential(token):
    # An older 43-character account token can also start with pkg_.
    return token is not None and re.fullmatch(r"pkg_[A-Za-z0-9_-]{43}", token) is not None


def dispatch_credential(token):
    return token is not None and re.fullmatch(r"run_[A-Za-z0-9_-]{43}", token) is not None


def space_credential(token):
    return token is not None and SPACE_TOKEN.fullmatch(token) is not None


def credential(name):
    key = f"GIT_PLATFORM_TOKEN_{name}" if name else "GIT_PLATFORM_TOKEN"
    token = os.environ.get(key, "")
    if (
        not re.fullmatch(r"[!-~]+", token)
        or space_credential(token)
        or name
        and (package_credential(token) or dispatch_credential(token))
    ):
        raise UsageError(f"Set {key} to an account or repository token.")
    return token


def select(args):
    document, _ = load()
    bindings = document["bindings"]
    name = args.account
    source = "flag"
    if not name and bindings:
        name = bindings.get(_worktree(bindings))
        source = "binding"
    origin = configured_origin()
    user = None
    if name:
        profile = document["accounts"].get(name)
        if profile is None:
            raise UsageError("Unknown account. Check gp account list.")
        if (HTTPS in os.environ or URL in os.environ) and origin != profile["origin"]:
            raise UsageError("Configured origin differs from the selected account.")
        origin, user = profile["origin"], profile["user"]
    args.account = name
    token = None if args.anonymous or args.action == "schema" else credential(name)
    return Client(origin, token, name, source if name else "environment", user)


def administer(args):
    if args.account or args.anonymous:
        raise UsageError("Account commands take no --account or --anonymous.")
    document, snapshot = load()
    accounts, bindings = document["accounts"], document["bindings"]
    if args.edit == "list":
        return {
            "items": [
                dict(
                    name=key,
                    **accounts[key],
                    bindings=sorted(p for p, v in bindings.items() if v == key),
                )
                for key in sorted(accounts)
            ]
        }
    if args.edit == "unbind":
        path = args.path if args.path is not None else _worktree()
        if not absolute(path):
            raise UsageError("Use the exact absolute worktree root.")
        if bindings.pop(path, None) is None:
            return {"ok": True}
    elif args.edit == "add":
        if args.name in accounts:
            raise UsageError("Account already exists.")
        origin = normalize(args.origin, https=args.origin.startswith("https://"))
        Client(origin, credential(args.name), args.name, "flag", args.user).verify()
        accounts[args.name] = dict(origin=origin, user=args.user)
    elif args.name not in accounts:
        raise UsageError("Unknown account. Check gp account list.")
    elif args.edit == "remove":
        if args.name in bindings.values():
            raise UsageError("Unbind every worktree before removing this account.")
        del accounts[args.name]
    else:
        path = _worktree()
        if bindings.get(path) == args.name:
            return {"ok": True}
        if path in bindings and not args.replace:
            raise UsageError("Worktree already bound. Confirm with --replace.")
        bindings[path] = args.name
    save(document, snapshot)
    return {"ok": True}
