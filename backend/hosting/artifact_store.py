"""Private, immutable run outputs. The execution lock serializes file writes and cleanup."""

import hashlib
import os
import re
import stat
from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Sum
from django.utils import timezone

from . import files, layout
from .errors import Unavailable, invalid
from .models import RunArtifact, Space

RUN_LIMIT = 16 * 1024**2
MAX_FILES = 4096
PURGE_BATCH = 64


def validate(spec):
    if (
        not isinstance(spec, dict)
        or spec.keys() not in ({"filename"}, {"filename", "space", "version"})
        or not isinstance(spec["filename"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", spec["filename"])
        or spec["filename"].endswith(".")
    ):
        raise invalid(
            "Give the artifact a single filename using letters, digits, dots, hyphens or underscores."
        )
    if "space" in spec and (
        not isinstance(spec["space"], str)
        or not re.fullmatch("[0-9a-f]{32}", spec["space"])
        or type(spec["version"]) is not int
        or not 0 < spec["version"] < 2**53
    ):
        raise invalid("Select an active private space and its current audience version.")


def current(repo, spec):
    return (
        "space" not in spec
        or Space.objects.filter(
            repo=repo,
            repo__mode_record__mode="hybrid",
            pk=spec["space"],
            version=spec["version"],
            sealed=False,
        ).exists()
    )


def path(run, step, *, create=False):
    # Use the verified run identity, never an output filename, for host paths.
    if not re.fullmatch("[a-f0-9]{32}", run.claim or "") or not re.fullmatch(
        "[a-z0-9_-]{1,32}", step
    ):
        raise OSError("Invalid artifact identity")
    directory = settings.DATA
    for part in ("artifacts", str(run.repo_id)):
        directory /= part
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("Artifact storage must be private")
    return directory / f"{run.claim}-{step}"


def publish(run, outputs):
    """Called inside final run authorization. A crash leaves a recoverable execution claim."""
    declarations = {s["name"]: s["artifact"] for s in run.workflow.expanded if "artifact" in s}
    if outputs.keys() != declarations.keys():
        return "artifact_invalid"
    if not outputs:
        return None
    if not all(current(run.repo, spec) for spec in declarations.values()):
        return "artifact_audience"
    now = timezone.now()
    usage = RunArtifact.objects.filter(run__repo=run.repo, purged=False).aggregate(
        count=Count("pk"), total=Sum("size", default=0)
    )
    size = sum(map(len, outputs.values()))
    if (
        size > RUN_LIMIT
        or usage["count"] + len(outputs) > MAX_FILES
        or (usage["total"] + size > settings.ARTIFACT_BYTES)
    ):
        return "artifact_quota"
    for step, body in outputs.items():
        spec = declarations[step]
        target = path(run, step, create=True)
        with os.fdopen(
            os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        RunArtifact.objects.create(
            run=run,
            step=step,
            filename=spec["filename"],
            space_id=spec.get("space"),
            size=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            expires_at=now + timedelta(days=settings.ARTIFACT_DAYS),
        )
    # SQLite may commit the references only after the directory entries are durable.
    layout.sync(target.parent)
    layout.sync(target.parent.parent)
    layout.sync(settings.DATA)
    return None


def discard(run, step):
    try:
        target = path(run, step)
        target.unlink(missing_ok=True)
        layout.sync(target.parent)
    except FileNotFoundError:
        pass


def interrupted(run):
    for step in run.workflow.expanded:
        if "artifact" in step:
            discard(run, step["name"])


def purge(repo):
    expired = (
        RunArtifact.objects.filter(run__repo=repo, purged=False, expires_at__lte=timezone.now())
        .select_related("run")
        .order_by("expires_at")
    )
    rows = list(expired[: PURGE_BATCH + 1])
    for row in rows[:PURGE_BATCH]:
        discard(row.run, row.step)
        row.purged = True
        row.save(update_fields=["purged"])
    return len(rows) > PURGE_BATCH


def read(row):
    try:
        fd = os.open(path(row.run, row.step), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != row.size or info.st_nlink != 1:
                raise OSError
            return files.attachment(row, stream.read(row.size + 1))
    except OSError:
        raise Unavailable("Artifact storage") from None
