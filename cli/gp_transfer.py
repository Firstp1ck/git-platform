"""Bounded transfers for discussion files, release assets and packages."""

import base64
import hashlib
import json
import os
import secrets
import signal
import stat
from contextlib import contextmanager

from gp_response import MAX_FILE_SIZE, filename


class UsageError(Exception):
    pass


@contextmanager
def deadline(seconds):
    def expired(signum, frame):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(seconds)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def parent_directory(path):
    # Pin each directory without following links, including during publication.
    parent, name = os.path.split(path)
    if not name or name in (".", ".."):
        raise UsageError("Specify a file path.")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH
    directory = os.open("/" if os.path.isabs(path) else ".", flags)
    try:
        for part in parent.split("/"):
            if part and part != ".":
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
        yield directory, name
    finally:
        os.close(directory)


def read_upload(path, limit=MAX_FILE_SIZE):
    try:
        with parent_directory(path) as (directory, name):
            original = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(original.st_mode):
                raise UsageError("Upload a regular file without symlinks.")
            # O_NONBLOCK prevents a FIFO swapped in before open from stalling gp.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            fd = os.open(name, flags, dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(fd)
                if not os.path.samestat(original, info) or not stat.S_ISREG(info.st_mode):
                    raise UsageError("Upload file changed. Check the original path.")
                if not 1 <= info.st_size <= limit:
                    size = "16 MiB" if limit == MAX_FILE_SIZE else f"{limit // 1024} KiB"
                    raise UsageError(f"Upload a file between 1 byte and {size}.")
                data = source.read(limit + 1)
                if len(data) != info.st_size:
                    raise UsageError("File size changed while reading. Check the file.")
                return data
    except OSError as error:
        raise UsageError("Cannot read upload. Use a regular file without symlinks.") from error


def checked_bytes(args, limit=MAX_FILE_SIZE):
    if args.request_id and not args.sha256:
        raise UsageError("File uploads with --request-id require the original --sha256 HEX.")
    data = read_upload(args.file, limit)
    digest = hashlib.sha256(data).hexdigest()
    if args.sha256 is not None and args.sha256 != digest:
        raise UsageError(
            "Upload differs from --sha256. Check the original bytes and lowercase digest."
        )
    args.sha256 = digest
    return data


def prepare_upload(args, fields):
    if args.filename is None:
        args.filename = os.path.basename(args.file)
    if not filename(args.filename):
        raise UsageError("Invalid filename. Choose a safe --filename of up to 120 characters.")
    data = checked_bytes(args)
    fields.update(filename=args.filename, size=str(len(data)), sha256=args.sha256)
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    header = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    if len(header) > 4096:
        raise UsageError("Upload metadata exceeds 4,096 bytes.")
    return data, header


def verified_content(response, expected):
    size, digest = expected["size"], expected["sha256"]
    headers = response.headers
    if (
        headers.get_all("Content-Length") != [str(size)]
        or headers.get_all("X-Content-SHA256") != [digest]
        or headers.get_all("Content-Type") != ["application/octet-stream"]
        or "Content-Encoding" in headers
        or "Transfer-Encoding" in headers
    ):
        return None
    data = response.read(size + 1)
    if len(data) == size and hashlib.sha256(data).hexdigest() == digest:
        return data
    return None


@contextmanager
def destination(path):
    if path == "-":
        raise UsageError("Specify a new --output file, not stdout.")
    try:
        with parent_directory(path) as (directory, name):
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                yield directory, name
            else:
                raise UsageError("The --output path already exists. Choose a new file.")
    except OSError as error:
        raise UsageError(
            "Cannot use --output. Choose an existing directory without symlinks."
        ) from error


def publish_file(directory, name, data):
    temporary = ".gp-" + secrets.token_hex(16)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        # link fails atomically if another writer claimed the destination.
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=directory)
