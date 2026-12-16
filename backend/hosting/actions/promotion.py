"""Members list a run's Actions artifacts; writers copy an eligible one into a release.

An artifact is eligible when it is the output a passing run would hand to another run (see
`artifact_access`): the run's latest attempt succeeded, a succeeded job of that attempt produced
it (directly or through a rerun's reused job), it is the newest artifact of its name, and it is
live. Promotion also requires the producing attempt's visibility and mode generations to equal the
repository's current ones, so bytes made for a narrower audience are never published to a wider
one. The client confirms the release, filename, digest and visibility it reviewed, and the release
must point at the commit the run tested. Promotion reuses the release permissions and receipts of
native artifact promotion.
"""

import hashlib

from django.db import transaction
from django.utils import timezone

from .. import artifact_store, distribution, files
from ..collaboration import positive, submission
from ..errors import Problem, Unavailable, missing
from ..models import ActionJob, Repository, RepositoryMode, RunArtifact
from . import grants
from .scheduler import lookup_run


def _latest(run):
    return run.attempts.order_by("-attempt_number").first()


def _run_rows(run):
    return RunArtifact.objects.select_related("reservation__job__attempt").filter(
        reservation__isnull=False, reservation__job__attempt__run=run
    )


def _eligible_ids(run, repo):
    """IDs of `run`'s artifacts that may be promoted now, ignoring the target release."""
    latest = _latest(run)
    # Bytes a fork revision produced never become a release asset.
    if latest is None or latest.status != "succeeded" or grants.untrusted_run(run):
        return set()
    # The caller's repository row may predate a visibility or mode change; read both again.
    # Generations only grow, so a producer at the current ones implies the latest attempt is too.
    visibility = Repository.objects.values_list("visibility_version", flat=True).get(pk=repo.pk)
    mode = RepositoryMode.objects.values_list("version", flat=True).get(repo_id=repo.pk)
    jobs = ActionJob.objects.filter(attempt=latest, status="succeeded").values_list("pk", "reused_from_id")
    producers = {pk for row in jobs for pk in row if pk is not None}
    rows = (
        RunArtifact.objects.filter(
            reservation__job_id__in=producers,
            reservation__job__status="succeeded",
            reservation__job__attempt__visibility_version=visibility,
            reservation__job__attempt__mode_version=mode,
            purged=False,
            expires_at__gt=timezone.now(),
        )
        .order_by("-reservation__job__attempt__attempt_number", "-pk")
        .values_list("pk", "filename")
    )
    seen, eligible = set(), set()
    for pk, filename in rows:
        if filename not in seen:
            seen.add(filename)
            if files.valid_filename(filename):
                eligible.add(pk)
    return eligible


def _serialize(row, eligible):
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
        "expired": row.purged or row.expires_at <= timezone.now(),
        "promotable": row.pk in eligible,
    }


def listing(repo, run_id):
    """Every Actions artifact of the run, newest attempt first, with its promotion eligibility."""
    run = lookup_run(repo, run_id)
    eligible = _eligible_ids(run, repo)
    rows = _run_rows(run).order_by("-reservation__job__attempt__attempt_number", "-pk")
    return {"items": [_serialize(row, eligible) for row in rows]}


def _source(repo, run_id, artifact_id, data):
    """The artifact to promote, after every check that does not involve the release."""
    run = lookup_run(repo, run_id)
    item = _run_rows(run).filter(pk=artifact_id).first()
    if item is None:
        raise missing()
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

