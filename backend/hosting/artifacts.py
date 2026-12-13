"""Only run and space readers may discover or retrieve private output."""

from django.db import transaction
from django.utils import timezone

from . import admission, artifact_store, distribution, files
from .api import endpoint, fields, newest, read_snapshot
from .collaboration import cursor, positive, submission
from .errors import Problem, missing
from .models import RunArtifact
from .spaces import access


def rows(repo):
    return RunArtifact.objects.filter(run__repo=repo, run__status="success").select_related(
        "run__workflow__author", "space__repo"
    )


def permitted(actor, repo, item):
    if item.space_id is None:
        return True
    return (
        not actor.scoped
        and repo.mode_record.mode == "hybrid"
        and item.space.repo_id == repo.pk
        and access.role(item.space, actor.user) is not None
    )


def expired(item):
    return item.purged or item.expires_at <= timezone.now()


def metadata(item):
    return {
        "id": item.pk,
        "filename": item.filename,
        "size": item.size,
        "sha256": item.sha256,
        "author": item.run.workflow.author.username,
        "created_at": item.run.finished_at,
        "removed_at": item.expires_at if expired(item) else None,
        "expires_at": item.expires_at,
        "step": item.step,
        "media": "other",
        "audience": "space" if item.space_id else "members",
    }


@endpoint("GET", member=True, atomic_read=True)
def listing(request, repo, run_id):
    fields(request)
    run = admission.find(repo, run_id)
    return {
        "items": [
            metadata(item)
            for item in rows(repo).filter(run=run).order_by("pk")
            if permitted(request.principal, repo, item)
        ]
    }


@endpoint("GET", atomic_read=True)
def space_listing(request, repo, name):
    space = access.current(request.principal, repo, name)
    return newest(rows(repo).filter(space=space), cursor(request), metadata)


def active(item):
    if expired(item):
        raise Problem(410, "artifact_expired", "This build artifact has expired.")


def retrieve(lookup, content):
    with read_snapshot():
        item = lookup()
        if not content:
            return metadata(item)
        active(item)
    try:
        response = artifact_store.read(item)
    finally:
        # Recheck the complete parent chain after I/O, including revocation
        # during verification or expiry while the bytes were being read.
        with read_snapshot():
            active(lookup())
    return response


@endpoint("GET", member=True)
def detail(request, repo, run_id, file_id, content=None):
    fields(request)
    actor = request.principal

    def lookup():
        distribution.read_access(actor, repo, discussion=True)
        item = distribution.one(rows(repo), run_id=run_id, pk=file_id)
        if not permitted(actor, repo, item):
            raise missing()
        return item

    return retrieve(lookup, content)


@endpoint("GET")
def space_detail(request, repo, name, file_id, content=None):
    fields(request)

    def lookup():
        space = access.current(request.principal, repo, name)
        return distribution.one(rows(repo), space=space, pk=file_id)

    return retrieve(lookup, content)


@endpoint("POST", post="can_push")
def promote(request, repo, run_id, file_id):
    actor = request.principal
    receipt, data = submission(request, "release_id", "sha256", "visibility")

    def source():
        item = distribution.one(rows(repo), pk=file_id, run_id=run_id, space=None)
        active(item)
        if item.sha256 != data["sha256"]:
            raise files.mismatch()
        return item

    with transaction.atomic():
        if saved := distribution.check_write(actor, repo, receipt, data["visibility"]):
            return saved
        item = source()
    body = artifact_store.read(item).content
    with transaction.atomic():
        if saved := distribution.check_write(actor, repo, receipt, data["visibility"]):
            return saved
        item = source()
        release = distribution.one(repo.release_set, pk=positive(data["release_id"]))
        if release.commit != item.run.oid:
            raise Problem(409, "source_mismatch", "Choose a release at the tested commit.")
        if release.storedfile_set.filter(filename=item.filename).exists():
            raise distribution.duplicate()
        upload = files.Upload(item.filename, item.sha256, body)
        asset = files.store(repo, actor.user, upload, "asset", release=release)
        return distribution.publish(receipt, repo, "Promote workflow artifact", asset)
