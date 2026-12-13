"""Bounded Linux Git processes and publication of new checkouts."""

import base64
import ctypes
import http.client
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import ssl
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from gp_http import Failure, exchange, remaining
from gp_response import branch_name
from gp_transfer import UsageError, parent_directory

LIMIT = 1024 * 1024


def basic(client):
    pair = client.identity["user"] + ":" + client.token
    return "Basic " + base64.b64encode(pair.encode()).decode("ascii")


def output(process, end):
    stdout, stderr = bytearray(), bytearray()
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, stdout)
        streams.register(process.stderr, selectors.EVENT_READ, stderr)
        while streams.get_map():
            for key, _ in streams.select(remaining(end)):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    streams.unregister(key.fd)
                elif len(key.data) + len(chunk) > LIMIT:
                    raise Failure(
                        "git_limit", "Git output exceeded 1 MiB. Check the repository size."
                    )
                else:
                    key.data.extend(chunk)
    return process.wait(timeout=remaining(end)), bytes(stdout)


@contextmanager
def defer_interrupts():
    # Popen may already have forked while the parent still has no process handle.
    interrupted = False

    def defer(signum, frame):
        nonlocal interrupted
        interrupted = True

    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, defer)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if interrupted:
            raise KeyboardInterrupt


class Git:
    def __init__(self, home, end):
        self.end = end
        self.home = home
        self.executable = shutil.which("git")
        if not self.executable or not os.path.isabs(self.executable):
            raise Failure("git_missing", "Install Git and check PATH.")

    def run(self, *args, cwd=None, client=None, objects=None, check=True):
        env = dict(
            HOME=self.home,
            PATH=os.defpath,
            LC_ALL="C",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_ALLOW_PROTOCOL="",
            GIT_TERMINAL_PROMPT="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_TEMPLATE_DIR="",
        )
        if objects:
            # C-style quoting prevents a colon in a checkout path splitting the alternate.
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(objects, ensure_ascii=False)
        if client:
            env["GIT_ALLOW_PROTOCOL"] = client.origin.split(":")[0]
            if client.token:
                env.update(
                    GIT_CONFIG_COUNT="1",
                    GIT_CONFIG_KEY_0="http.extraHeader",
                    GIT_CONFIG_VALUE_0="Authorization: " + basic(client),
                )
            if client.origin.startswith("https://"):
                roots = ssl.get_default_verify_paths()
                if roots.cafile:
                    env["GIT_SSL_CAINFO"] = os.path.abspath(roots.cafile)
                # OpenSSL accepts a list of directories. Resolve them before Git changes cwd.
                paths = os.environ.get(roots.openssl_capath_env, roots.capath or "")
                if paths:
                    env["GIT_SSL_CAPATH"] = os.pathsep.join(
                        os.path.abspath(path) for path in paths.split(os.pathsep) if path
                    )
        command = [
            self.executable,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.proxy=",
            "-c",
            "http.sslVerify=true",
            "-c",
            "submodule.recurse=false",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            *args,
        ]
        try:
            remaining(self.end)
            with ExitStack() as stack:
                process = None
                try:
                    with defer_interrupts():
                        process = stack.enter_context(
                            subprocess.Popen(
                                command,
                                cwd=cwd,
                                env=env,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                start_new_session=True,
                            )
                        )
                    status, data = output(process, self.end)
                except BaseException:
                    if process is not None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    raise
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Failure(
                "git_error", "Git failed or timed out. Check the repository and connection."
            ) from error
        if not check:
            return status, data
        if status:
            raise Failure(
                "git_error",
                "Git operation failed. Check repository access and the requested branch.",
            )
        return data

    def version(self):
        data = self.run("--version", cwd=self.home)
        if not re.fullmatch(rb"git version [0-9][a-zA-Z0-9. +_-]*\n", data):
            raise Failure("git_error", "Check the installed Git version.")
        return data.decode().strip()


def worktree(bindings=None):
    for root in (Path.cwd(), *Path.cwd().parents):
        try:
            mode = (root / ".git").lstat().st_mode
        except FileNotFoundError:
            if bindings and str(root) in bindings:
                raise UsageError(
                    "Bound worktree metadata is missing. Check gp account list."
                ) from None
            continue
        if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
            if bindings is not None and str(root) not in bindings:
                return None
            with tempfile.TemporaryDirectory() as home:
                git = Git(home, time.monotonic() + 10)
                status, result = git.run("rev-parse", "--show-toplevel", cwd=root, check=False)
                if not status and result == os.fsencode(root) + b"\n":
                    return str(root)
        raise UsageError("Cannot verify the nearest Git worktree.")
    if bindings is None:
        raise UsageError("Run this command inside a Git worktree.")
    return None


def remote_name(origin, url):
    trusted = [origin]
    if origin == "http://127.0.0.1:80":
        trusted.append("http://127.0.0.1")
    for base in trusted:
        part = r"[a-z0-9][a-z0-9_-]{0,63}"
        match = re.fullmatch(re.escape(base) + rf"/git/({part}/{part})\.git", url)
        if match:
            return match[1]
    raise UsageError("Git URL must match the trusted origin, port and /git/OWNER/NAME.git.")


def local_url(git):
    def values(scope, key):
        status, data = git.run(
            "config", scope, "--no-includes", "-z", "--get-all", key, check=False
        )
        if status == 1 and not data:
            return []
        if status or not data.endswith(b"\0"):
            raise UsageError("Cannot read local Git configuration.")
        return data[:-1].split(b"\0")

    scopes = ["--local"]
    if git.run(
        "config",
        "--local",
        "--no-includes",
        "--bool",
        "--get",
        "extensions.worktreeConfig",
        check=False,
    ) == (0, b"true\n"):
        scopes.append("--worktree")
    urls = [url for scope in scopes for url in values(scope, "remote.origin.url")]
    if len(urls) != 1 or any(values(scope, "remote.origin.pushurl") for scope in scopes):
        raise UsageError("Require exactly one local origin URL and no pushurl.")
    try:
        return urls[0].decode("ascii")
    except UnicodeError as error:
        raise UsageError("Use a canonical Git origin URL.") from error


def local_origin(git, origin):
    return remote_name(origin, local_url(git))


def source(git, branch, oid):
    status, root = git.run("rev-parse", "--show-toplevel", check=False)
    if status or os.path.islink(os.path.join(os.fsdecode(root.removesuffix(b"\n")), ".git")):
        raise UsageError("Push from an ordinary worktree without a symlinked .git.")
    expected = f"refs/heads/{branch}\n".encode()
    if git.run("symbolic-ref", "--quiet", "HEAD", check=False) != (0, expected) or git.run(
        "rev-parse", "--verify", "HEAD", check=False
    ) != (0, oid.encode() + b"\n"):
        raise UsageError("Current branch or commit changed. Confirm the branch and HEAD again.")
    raw = git.run("rev-parse", "--path-format=absolute", "--git-common-dir")
    common = os.fsdecode(raw.removesuffix(b"\n"))
    if os.path.islink(os.path.join(common, "config")):
        raise UsageError("Refusing a symlinked Git configuration.")
    objects = os.path.join(common, "objects")
    if not os.path.isabs(objects) or os.path.islink(objects) or not os.path.isdir(objects):
        raise UsageError("Cannot verify the local Git object directory.")
    return objects


def valid_advertisement(data):
    prefix = b"001e# service=git-upload-pack\n0000"
    if not data or not data.startswith(prefix):
        return False
    offset = len(prefix)
    first = True
    while offset < len(data):
        header = data[offset : offset + 4]
        if not re.fullmatch(rb"[a-f0-9]{4}", header):
            return False
        size = int(header, 16)
        if not size:
            return offset + 4 == len(data)
        if not 4 < size <= 65520 or offset + size > len(data):
            return False
        line = data[offset + 4 : offset + size].removesuffix(b"\n")
        offset += size
        ref, separator, capabilities = line.partition(b"\0")
        if separator and (not first or not re.fullmatch(rb"[ -~]+", capabilities)):
            return False
        if first and ref == b"0" * 40 + b" capabilities^{}":
            return bool(separator) and data[offset:] == b"0000"
        match = re.fullmatch(rb"([0-9a-f]{40}) (HEAD|refs/[^\x00-\x20]+)", ref)
        if not match or match[1] == b"0" * 40:
            return False
        try:
            if not branch_name(match[2].removesuffix(b"^{}").decode(), limit=65520):
                return False
        except UnicodeError:
            return False
        first = False
    return False


def discover(client, repo):
    path = f"/git/{repo['owner']}/{repo['name']}.git/info/refs?service=git-upload-pack"
    try:
        status, data = exchange(
            client.origin,
            None,
            path,
            None,
            "doctor",
            client=client,
            basic=basic(client),
            limit=LIMIT,
        )
    except (OSError, http.client.HTTPException) as error:
        raise Failure(
            "git_transport", "Upload-pack discovery failed. Check the Git endpoint and TLS trust."
        ) from error
    if status in (401, 403):
        raise Failure(
            "git_auth",
            "Upload-pack rejected the credential. Check access with gp auth status.",
            1,
            status=status,
        )
    if status != 200 or not valid_advertisement(data):
        raise Failure(
            "git_transport",
            "Invalid upload-pack advertisement. Check smart HTTP support and proxy settings.",
        )
    return True


@contextmanager
def destination(path):
    if not path:
        raise UsageError("Specify a new checkout directory.")
    with parent_directory(path.rstrip("/")) as (parent, name):
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise UsageError("Destination already exists. Choose a new directory.")
        yield parent, name


@contextmanager
def stage(parent):
    temporary = ".gp-" + secrets.token_hex(16)
    os.mkdir(temporary, 0o700, dir_fd=parent)
    fd = os.open(temporary, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        original = os.fstat(fd)
        if original.st_uid != os.geteuid() or original.st_mode & 0o077:
            raise UsageError("Checkout staging directory is not private.")
        os.mkdir("checkout", 0o700, dir_fd=fd)
        try:
            yield fd, f"/proc/self/fd/{fd}/checkout"
        finally:
            # Publication moves checkout out. Never recurse through the shared parent.
            with suppress(FileNotFoundError):
                shutil.rmtree("checkout", dir_fd=fd)
            with suppress(FileNotFoundError):
                current = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                if os.path.samestat(original, current):
                    os.rmdir(temporary, dir_fd=parent)
    finally:
        os.close(fd)


def publish(fd, parent, name, path):
    with parent_directory(path.rstrip("/")) as (current, _):
        if not os.path.samestat(os.fstat(parent), os.fstat(current)):
            raise UsageError("Destination directory changed during checkout.")
    # rename(2) would silently replace a competing writer's empty directory.
    rename = getattr(ctypes.CDLL(None), "renameat2", None)
    no_replace = 1
    if not rename or rename(fd, b"checkout", parent, os.fsencode(name), no_replace):
        raise Failure(
            "publish_failed", "Cannot publish checkout. Check that the destination is still free."
        )


def fetch(git, client, repo, cwd, branch=None, *, fork=None):
    git.run("init", "--template=", "--initial-branch=main", ".", cwd=cwd)
    git.run("remote", "add", "origin", repo["clone_url"], cwd=cwd)
    if fork:
        ref, oid = fork["ref"], fork["head_oid"]
        # Git patterns may also match a branch ending in the requested ref.
        advertised = git.run("ls-remote", "--refs", "origin", ref, cwd=cwd, client=client)
        if f"{oid}\t{ref}\n".encode() not in advertised.splitlines(keepends=True):
            raise Failure("revision_changed", "The published proposal is missing or changed.")
        # Git also tries prefixed names if the advertised ref disappears
        # between connections. Exclude those in the fetch itself.
        git.run(
            "fetch",
            "--no-recurse-submodules",
            "--no-tags",
            "origin",
            ref,
            "^refs/heads/*",
            "^refs/tags/*",
            "^refs/remotes/*",
            "^refs/refs/*",
            cwd=cwd,
            client=client,
        )
        expected = (oid + "\n").encode()
        if (
            git.run("rev-parse", "--verify", "FETCH_HEAD", cwd=cwd) != expected
            or git.run("cat-file", "-t", oid, cwd=cwd) != b"commit\n"
        ):
            raise Failure(
                "revision_changed", "The fetched proposal differs from the published commit."
            )
        git.run("checkout", "--detach", oid, "--", cwd=cwd)
        if git.run("rev-parse", "--verify", "HEAD", cwd=cwd) != expected:
            raise Failure("git_error", "Cannot verify the checked out proposal.")
        return oid
    name = branch if branch is not None else "*"
    git.run(
        "fetch",
        "--no-recurse-submodules",
        "--no-tags",
        "origin",
        f"refs/heads/{name}:refs/remotes/origin/{name}",
        cwd=cwd,
        client=client,
    )
    ref = "refs/remotes/origin/" + (branch or "main")
    status, data = git.run("rev-parse", "--verify", "--quiet", ref, cwd=cwd, check=False)
    if status == 1 and branch is None:
        return None
    if status or not re.fullmatch(rb"[0-9a-f]{40}\n", data):
        raise Failure("git_error", "Failed to read the fetched commit.")
    oid = data.decode().strip()
    if branch is None:
        git.run("checkout", "-b", "main", "--track", ref, "--", cwd=cwd)
    else:
        git.run("checkout", "--detach", oid, "--", cwd=cwd)
    return oid


def transmit(git, client, repo, branch, oid, objects):
    ref = f"refs/heads/{branch}"
    status, data = git.run(
        "push",
        "--porcelain",
        "--no-verify",
        "--no-follow-tags",
        "--recurse-submodules=no",
        repo["clone_url"],
        f"{oid}:{ref}",
        cwd=git.home,
        client=client,
        objects=objects,
        check=False,
    )
    rows = [line.split(b"\t") for line in data.split(b"\n") if b"\t" in line]
    if len(rows) == 1 and len(rows[0]) == 3:
        flag, pair, summary = rows[0]
        if pair == f"{oid}:{ref}".encode():
            if flag == b"!" and summary.startswith((b"[rejected]", b"[remote rejected]")):
                raise Failure("push_rejected", "Git rejected the requested branch update.")
            if not status and flag in (b" ", b"*", b"="):
                return
    raise Failure("push_unverified", "No confirmed acknowledgment from Git.")
