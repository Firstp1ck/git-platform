import fcntl
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch

from . import languages
from .access import authorized, forbidden, unrestricted
from .api import available_name, endpoint, newest, repo_data
from .collaboration import conflict, cursor, replay, submission
from .discovery import readable
from .errors import GIT_LIMIT, Limit, Problem, invalid, missing
from .git import READ_TIMEOUT, git
from .membership import slug
from .models import Fork, Receipt, Repository

LOCK_TIMEOUT = 3
MARKER = ".fork-reservation"


def retry():
    return Problem(503, "service_unavailable", "Retry the same fork request.")


class PackOverflow(Problem):
    def __init__(self):
        super().__init__(
            413,
            "limit_exceeded",
            "The fork pack exceeds 64 MiB. Cancel the pending fork to release its name.",
        )


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise retry()


@contextmanager
def target_lock(target_id):
    root = settings.DATA / "repos"
    root.mkdir(mode=0o700, exist_ok=True)
    private_directory(root)
    # Keep a stable inode even with waiters left behind by cancellation.
    fd = os.open(root / f".fork-{target_id}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise retry()
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise retry() from None
                time.sleep(min(remaining, 0.05))
                if time.monotonic() >= deadline:
                    raise retry() from None
        yield root


def paths(root, fork):
    return root / f".fork-{fork.target_id}-{fork.staging_id.hex}", root / f"{fork.target_id}.git"


def verify_marker(path, fork):
    marker = path / MARKER
    info = marker.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_size != 32
        or marker.read_bytes() != fork.staging_id.hex.encode()
    ):
        raise retry()


def cleanup(root, fork):
    # A crash after rename but before COMMIT leaves the marker at the final
    # path. A bare repo or matching name alone is never evidence of ownership.
    owned = []
    for path in paths(root, fork):
        try:
            private_directory(path)
        except FileNotFoundError:
            continue
        verify_marker(path, fork)
        owned.append(path)
    for path in owned:
        shutil.rmtree(path)


@contextmanager
def staging(root, fork):
    cleanup(root, fork)
    stage, final = paths(root, fork)
    stage.mkdir(mode=0o700)
    with (stage / MARKER).open("xb") as marker:
        marker.write(fork.staging_id.hex.encode())
    try:
        yield stage, final
    finally:
        # Once renamed, only the next lock holder may recover the directory
        # after checking whether the SQL commit actually succeeded.
        if os.path.lexists(stage):
            private_directory(stage)
            verify_marker(stage, fork)
            shutil.rmtree(stage)


def snapshot(deadline, **location):
    return git(
        "for-each-ref",
        "--format=%(objectname) %(refname)",
        "refs/heads/",
        "refs/tags/",
        deadline=deadline,
        **location,
    )


def transfer(source, stage):
    deadline = time.monotonic() + READ_TIMEOUT
    captured = snapshot(deadline, repo=source)
    revisions = bytearray()
    commands = bytearray()
    for row in captured.split(b"\n"):
        if row:
            oid, _, ref = row.partition(b" ")
            if not re.fullmatch(rb"[a-f0-9]{40}", oid) or not ref.startswith(
                (b"refs/heads/", b"refs/tags/")
            ):
                raise retry()
            revisions.extend(oid + b"\n")
            commands.extend(b"create " + ref + b" " + oid + b"\n")
    git(
        "init",
        "--bare",
        "--template=",
        "--initial-branch=main",
        "--object-format=sha1",
        str(stage),
        deadline=deadline,
    )
    env = {"GIT_DIR": str(stage)}
    try:
        pack = git(
            "pack-objects",
            "--stdout",
            "--revs",
            repo=source,
            body=revisions,
            limit=GIT_LIMIT,
            deadline=deadline,
        )
    except Limit:
        raise PackOverflow() from None
    git(
        "index-pack",
        "--stdin",
        "--strict",
        f"--max-input-size={GIT_LIMIT}",
        env=env,
        body=pack,
        deadline=deadline,
    )
    git("update-ref", "--stdin", env=env, body=commands, deadline=deadline)
    if snapshot(deadline, env=env) != captured:
        raise retry()
    git("fsck", "--strict", env=env, deadline=deadline)


def source_access(actor, source_id):
    actor.revalidate()
    source = authorized(actor, pk=source_id)
    unrestricted(actor)
    if source.visibility != "public":
        raise forbidden()
    return source


def reservation(actor, source, attempt, name, *, create=False):
    fork = (
        Fork.objects.select_related("target")
        .filter(owner=actor.user, request_id=attempt.request_id)
        .first()
    )
    if fork:
        if fork.source_id != source.pk or fork.target.name != name or fork.target.ready:
            raise conflict()
        return fork
    if not create:
        raise conflict()
    available_name(actor.user, slug(name))
    return Fork.objects.create(
        target=Repository.objects.create(owner=actor.user, name=name),
        source=source,
        owner=actor.user,
        request_id=attempt.request_id,
        staging_id=uuid4(),
    )


@endpoint("POST", post=None)
def create(request, repo):
    actor = request.principal
    with transaction.atomic():
        source = source_access(actor, repo.pk)
        attempt, data = submission(request, "name")
        if previous := replay(attempt, fork=True):
            return previous
        target_id = reservation(actor, source, attempt, **data, create=True).target_id
    with target_lock(target_id) as root:
        with transaction.atomic():
            source = source_access(actor, repo.pk)
            if previous := replay(attempt, fork=True):
                return previous
            fork = reservation(actor, source, attempt, **data)
            if fork.target_id != target_id:
                raise conflict()
        with staging(root, fork) as (stage, final):
            failure = None
            try:
                transfer(source, stage)
            except (Problem, OSError) as error:
                failure = error
            with transaction.atomic():
                current = source_access(actor, repo.pk)
                if current.visibility_version != source.visibility_version:
                    raise retry()
                if isinstance(failure, PackOverflow):
                    raise failure
                if failure:
                    raise retry() from failure
                current_fork = reservation(actor, current, attempt, **data)
                if current_fork.pk != fork.pk or os.path.lexists(final):
                    raise retry()
                private_directory(stage)
                verify_marker(stage, current_fork)
                stage.rename(final)
                fork.target.ready = True
                fork.target.save(update_fields=["ready"])
                attempt.response = {"id": target_id}
                attempt.save(force_insert=True)
            languages.refresh(fork.target)
            return attempt.response


def pending_data(request, fork):
    source = fork.public_source
    return {
        "id": fork.target_id,
        "name": fork.target.name,
        "request_id": str(fork.request_id),
        "source": repo_data(request, source) if source else None,
    }


@endpoint("GET", atomic_read=True)
def pending(request):
    unrestricted(request.principal)
    public = readable(request.principal).filter(visibility="public")
    rows = (
        Repository.objects.filter(owner=request.user, ready=False, fork__isnull=False)
        .select_related("fork")
        .prefetch_related(Prefetch("fork__source", queryset=public, to_attr="public_source"))
    )
    return newest(rows, cursor(request), lambda row: pending_data(request, row.fork))


def cancellation(actor, attempt, target_id, name):
    actor.revalidate()
    unrestricted(actor)
    if replay(attempt):
        return None
    fork = (
        Fork.objects.select_related("target")
        .filter(
            target_id=target_id, target__ready=False, target__owner=actor.user, owner=actor.user
        )
        .first()
    )
    if not fork:
        raise missing()
    if fork.target.name != name:
        raise invalid()
    return fork


@endpoint("POST")
def cancel(request, target_id):
    actor = request.principal
    unrestricted(actor)
    attempt, data = submission(request, "name")
    with transaction.atomic():
        if not cancellation(actor, attempt, target_id, **data):
            return {"ok": True}
    with target_lock(target_id) as root:
        with transaction.atomic():
            fork = cancellation(actor, attempt, target_id, **data)
            if not fork:
                return {"ok": True}
            cleanup(root, fork)
            fork.target.delete()
            # No incoming endpoint can match the retired request.
            Receipt.objects.create(
                author=actor.user,
                request_id=fork.request_id,
                endpoint="",
                payload_digest="",
                response={},
            )
            attempt.response = {"ok": True}
            attempt.save(force_insert=True)
            return attempt.response
