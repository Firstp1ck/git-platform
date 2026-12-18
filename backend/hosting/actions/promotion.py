"""Members download verified Actions artifacts. Writers can also promote them to a release.

An artifact is eligible when it is the output a passing run would hand to another run (see
`artifact_access`): the run's latest attempt succeeded, a succeeded job of that attempt produced
it (directly or through a rerun's reused job), it is the newest artifact of its name, and it is
live. Both the latest and producing attempts need visibility and mode generations equal to the
repository's current ones, so bytes made for a narrower audience are never published to a wider
one. For promotion, the client confirms the release, filename, digest and visibility it reviewed, and the release
must point at the commit the run tested. Promotion reuses the release permissions and receipts of
native artifact promotion.
"""

import hashlib

from django.db import transaction
from django.utils import timezone

from .. import artifact_store, artifacts, distribution, files
from ..api import read_snapshot
from ..collaboration import positive, submission
from ..errors import Problem, Unavailable
from ..models import ActionJob, Repository, RepositoryMode, RunArtifact
from . import grants
from .scheduler import lookup_run


def _latest(run):
    return run.attempts.order_by("-attempt_number").first()


def _run_rows(run):
    return RunArtifact.objects.select_related("reservation__job__attempt").filter(
        reservation__isnull=False, reservation__job__attempt__run=run
    )


def _eligible_ids(run, repo, *, now=None):
    """Live outputs eligible for member download, before release filename checks."""
    latest = _latest(run)
    if latest is None or latest.status != "succeeded" or grants.untrusted_run(run):
        return set()
    # The caller's repository row may predate a visibility or mode change; read both again.
    visibility = Repository.objects.values_list("visibility_version", flat=True).get(pk=repo.pk)
    mode = RepositoryMode.objects.values_list("version", flat=True).get(repo_id=repo.pk)
    if (latest.visibility_version, latest.mode_version) != (visibility, mode):
        return set()
    jobs = ActionJob.objects.filter(attempt=latest, status="succeeded").values_list("pk", "reused_from_id")
    producers = {pk for row in jobs for pk in row if pk is not None}
    rows = (
        RunArtifact.objects.filter(
            reservation__job_id__in=producers,
            reservation__job__status="succeeded",
            reservation__job__attempt__visibility_version=visibility,
            reservation__job__attempt__mode_version=mode,
            purged=False,
            expires_at__gt=now if now is not None else timezone.now(),
        )
        .order_by("-reservation__job__attempt__attempt_number", "-pk")
        .values_list("pk", "filename")
    )
    seen, eligible = set(), set()
    for pk, filename in rows:
        if filename not in seen:
            seen.add(filename)
            eligible.add(pk)
    return eligible


def _serialize(row, eligible, now):
    job = row.reservation.job
    return {
        "id": row.pk,
        "name": row.filename,
        "size": row.size,
        "sha256": row.sha256,
        "attempt_number": job.attempt.attempt_number,
        "job": job.job_id,
        "job_status": job.status,
        "expires_at": row.expires_at,
        "expired": row.purged or row.expires_at <= now,
        "promotable": row.pk in eligible and files.valid_filename(row.filename),
    }


def listing(repo, run_id):
    """Every Actions artifact of the run, newest attempt first, with its promotion eligibility."""
    run = lookup_run(repo, run_id)
    now = timezone.now()
    eligible = _eligible_ids(run, repo, now=now)
    rows = _run_rows(run).order_by("-reservation__job__attempt__attempt_number", "-pk")
    return {"items": [_serialize(row, eligible, now) for row in rows]}


def download(actor, repo, run_id, artifact_id):
    def lookup():
        distribution.read_access(actor, repo, discussion=True)
        run = lookup_run(repo, run_id)
        item = distribution.one(_run_rows(run), pk=artifact_id)
        eligible = _eligible_ids(run, repo)
        artifacts.active(item)
        if item.pk not in eligible:
            raise Problem(
                409, "artifact_not_downloadable", "This artifact is not available for download."
            )
        return item

    with read_snapshot():
        item = lookup()
    try:
        return files.attachment(item, artifact_store.content(item), filename=f"artifact-{item.pk}")
    finally:
        # Access loss or expiry takes precedence even when storage verification failed.
        with read_snapshot():
            lookup()


def _source(repo, run_id, artifact_id, data):
    """The artifact to promote, after every check that does not involve the release."""
    run = lookup_run(repo, run_id)
    item = distribution.one(_run_rows(run), pk=artifact_id)
    if not files.valid_filename(item.filename):
        # Actions names allow characters a release asset cannot hold; the asset keeps the name.
        raise Problem(
            409,
            "artifact_name_unsupported",
            "A release asset needs a name of up to 120 letters, digits, spaces, dots, underscores "
            "or hyphens that starts with a letter or digit and does not end with a space or dot.",
        )
    if item.pk not in _eligible_ids(run, repo):
        raise Problem(
            409,
            "artifact_not_promotable",
            "Only a live artifact of a succeeded job in the run's latest passing attempt, made for "
            "the repository's current visibility, can be promoted.",
        )
    if data["filename"] != item.filename:
        raise Problem(409, "artifact_changed", "Review the artifact's name before promoting it.")
    if data["sha256"] != item.sha256:
        raise files.mismatch()
    return run, item


def promote(request, repo, run_id, artifact_id):
    """Copy one eligible artifact into a release as an asset; returns `{"id": asset_id}`.

    Fields: `request_id`, `release_id`, `filename`, `sha256` and `visibility`, which must match
    the artifact and repository the writer reviewed. Raises 404 for an unknown run, artifact or
    release, 409 `artifact_name_unsupported`, `artifact_not_promotable`, `artifact_changed`,
    `source_mismatch`, `publication_exists` or `visibility_changed`, 400 `digest_mismatch`, and
    503 when the stored bytes no longer match their digest. A repeated request with the same receipt returns the
    first answer.
    """
    actor = request.principal
    receipt, data = submission(request, "release_id", "filename", "sha256", "visibility")
    release_id = positive(data["release_id"])
    with transaction.atomic():
        if saved := distribution.check_write(actor, repo, receipt, data["visibility"]):
            return saved
        _run, item = _source(repo, run_id, artifact_id, data)
    # Reading outside the write transaction keeps the lock short; every check repeats below.
    body = artifact_store.content(item)
    if hashlib.sha256(body).hexdigest() != item.sha256:
        raise Unavailable("Artifact storage")
    with transaction.atomic():
        if saved := distribution.check_write(actor, repo, receipt, data["visibility"]):
            return saved
        run, item = _source(repo, run_id, artifact_id, data)
        release = distribution.one(repo.release_set, pk=release_id)
        if release.commit != run.source_commit:
            raise Problem(409, "source_mismatch", "Choose a release at the commit the run tested.")
        if release.storedfile_set.filter(filename=item.filename).exists():
            raise distribution.duplicate()
        asset = files.store(repo, actor.user, files.Upload(item.filename, item.sha256, body), "asset", release=release)
        return distribution.publish(receipt, repo, "Promote Actions artifact", asset)

