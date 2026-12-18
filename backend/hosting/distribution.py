"""Repository attachments, release publication and generic packages."""

import re
from contextlib import contextmanager

from django.db import transaction
from django.http import JsonResponse

from . import events, files, sources
from .actions import events as actions_events
from .access import auth_required, authorized, forbidden, permissions, reauthorize
from .api import endpoint, fields, newest, read_snapshot
from .browse import browse_commit
from .browse import overview as root_overview
from .collaboration import cursor, positive, record, replay, submission
from .errors import Limit, Problem, Unavailable, invalid, missing
from .issues import get_issue
from .membership import log
from .models import Package, PackageToken, Release, Reply, Repository
from .publication import locked
from .reviews import get_pull


def member(actor, repo):
    if actor.user is None:
        raise auth_required()
    if permissions(actor, repo).role == "visitor":
        raise forbidden()


def publisher(actor):
    if actor.scoped and not isinstance(actor.token, PackageToken):
        raise forbidden()


def unchanged(snapshot, current):
    if current.visibility_version != snapshot.visibility_version:
        raise Unavailable("Repository visibility check")


def read_access(actor, repo, discussion=False):
    if actor.user:
        actor.revalidate()
    current = authorized(actor, pk=repo.pk)
    if discussion:
        member(actor, current)
    unchanged(repo, current)


@contextmanager
def checked_read(actor, repo, *, discussion=False, file=None):
    """Recheck current access even when the slow part of a read failed."""
    try:
        yield
    finally:
        with read_snapshot():
            read_access(actor, repo, discussion)
            if file is not None:
                file.refresh_from_db(fields=["removed_at"])
                files.active_file(file)


def one(rows, **lookup):
    result = rows.filter(**lookup).first()
    if not result:
        raise missing()
    return result


def root_object(repo, root, number):
    return get_issue(repo, number) if root == "issue" else get_pull(repo, number)


def attachment_data(row, number):
    target_id = number if row.target in ("issue", "pull") else getattr(row, row.target + "_id")
    return dict(files.file_data(row), target=row.target, target_id=target_id)


def attach(repo, author, root, number, data, upload):
    parent = root_object(repo, root, number)
    target = data["target"]
    identifier = positive(data["target_id"])
    links = {root: parent}
    if target == root:
        if identifier != number:
            raise missing()
    else:
        if root == "issue":
            messages = {"issue_comment": parent.issuecomment_set}
        else:
            messages = {
                "comment": parent.comment_set,
                "thread": parent.reviewthread_set,
                "reply": Reply.objects.filter(thread__pull=parent),
            }
        if target not in messages:
            raise invalid()
        links[target] = one(messages[target], pk=identifier)
    return {"id": files.store(repo, author, upload, target, **links).pk}


@endpoint("GET", "POST", atomic_read=True)
def attachments(request, repo, root, number):
    actor = request.principal
    member(actor, repo)
    if request.method == "POST":
        receipt, data = files.metadata(request, "target", "target_id")
        upload = files.receive(request, data)
        with transaction.atomic():
            current = reauthorize(actor, repo, "can_collaborate")
            return record(receipt, attach, current, actor.user, root, number, data, upload)
    parent = root_object(repo, root, number)
    rows = parent.storedfile_set.filter(repo=repo).select_related("author")
    return newest(rows, cursor(request), lambda row: attachment_data(row, number))


@endpoint("GET")
def file_detail(request, repo, file_id, root=None, number=None, release_id=None, content=None):
    actor = request.principal
    with read_snapshot():
        read_access(actor, repo, discussion=bool(root))
        fields(request)
        if root:
            parent = root_object(repo, root, number)
        else:
            parent = one(repo.release_set, pk=release_id)
        row = one(parent.storedfile_set.select_related("author"), pk=file_id, repo=repo)
        if not content:
            return attachment_data(row, number) if root else files.file_data(row)
    return download(actor, repo, row, discussion=bool(root))


def download(actor, repo, row, *, discussion=False):
    with checked_read(actor, repo, discussion=discussion, file=row):
        return files.verified_content(row)


@endpoint("GET")
def branch(request, repo):
    actor = request.principal
    with read_snapshot():
        read_access(actor, repo)
    name = fields(request, "name")["name"]
    with checked_read(actor, repo), locked(repo) as work:
        return {"name": name, "oid": sources.exact(work, "branch", name)}


@endpoint("GET")
def tags(request, repo, view=None):
    actor = request.principal
    with read_snapshot():
        read_access(actor, repo)
    if view in ("tree", "blob"):
        data = fields(request, "name", "oid", "path")
    else:
        data = fields(request, "name") if view == "tag" else fields(request)

    with checked_read(actor, repo), locked(repo) as work:
        if view in ("tree", "blob"):
            commit = sources.pinned_commit(work, "tag", data["name"], data["oid"])
            return browse_commit(repo, commit, data["path"], view, deadline=work.deadline)
        rows = sources.tags(work, data.get("name"))
        releases = repo.release_set.filter(ref__in=[row["name"] for row in rows])
        ids = {(name, oid): pk for name, oid, pk in releases.values_list("ref", "oid", "pk")}
        for row in rows:
            row["release_id"] = ids.get((row["name"], row["oid"]))
        return rows[0] if view else {"items": rows}


def publication_data(row):
    source = {"name": row.ref, "oid": row.oid, "commit": row.commit}
    if isinstance(row, Release):
        source["kind"] = "tag"
        extra = {"title": row.title}
        attribution = row
    else:
        source["kind"] = row.kind
        attribution = row.file
        extra = {"name": row.name, "version": row.version, "file": files.file_data(row.file)}
    return {
        "id": row.pk,
        "source": source,
        "author": attribution.author.username,
        "created_at": attribution.created_at,
        **extra,
    }


def package_key(data):
    key = {field: data[field] for field in ("name", "version")}
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value) for value in key.values()):
        raise invalid()
    return key


def packages_for(repo):
    return repo.package_set.filter(file__repo=repo, file__target="package").select_related(
        "file__author"
    )


def publication_detail(request, repo, *, release_id=None, package_id=None):
    actor = request.principal
    with read_snapshot():
        read_access(actor, repo)
        if release_id:
            fields(request)
            row = one(repo.release_set.select_related("author"), pk=release_id)
        elif package_id:
            fields(request)
            row = one(packages_for(repo), pk=package_id)
        else:
            row = one(packages_for(repo), **package_key(fields(request, "name", "version")))
        result = publication_data(row)
        if release_id:
            result["notes"] = row.notes

    with checked_read(actor, repo), locked(repo) as work:
        result["source_state"] = sources.source_state(work, result["source"])
    return result


def duplicate():
    return Problem(409, "publication_exists", "This name has already been published.")


def check_write(actor, repo, receipt, visibility):
    current = reauthorize(actor, repo, "can_push")
    publisher(actor)
    if saved := replay(receipt):
        return saved
    if visibility not in Repository.Visibility.values:
        raise invalid()
    if current.visibility != visibility:
        raise Problem(
            409, "visibility_changed", "Review the repository visibility before publishing."
        )
    unchanged(repo, current)


def publish(receipt, repo, action, row):
    log(repo, receipt.author, action, str(row.pk))
    receipt.response = {"id": row.pk}
    receipt.save(force_insert=True)
    return receipt.response


def publish_source(actor, repo, receipt, data, upload=None):
    with transaction.atomic():
        if saved := check_write(actor, repo, receipt, data["visibility"]):
            return saved
    if upload:
        key = package_key(data)
        kind, name = data["kind"], data["ref"]
    else:
        if not data["title"].strip() or len(data["title"]) > 200 or len(data["notes"]) > 16000:
            raise invalid("Use a title of 1–200 characters and notes of at most 16,000 characters.")
        kind, name = "tag", data["tag"]
    with locked(repo) as work:
        failure = None
        try:
            commit = sources.pinned_commit(work, kind, name, data["oid"])
        except Problem as error:
            failure = error
        with transaction.atomic():
            if saved := check_write(actor, repo, receipt, data["visibility"]):
                return saved
            if failure:
                raise failure
            source = {"repo": repo, "ref": name, "oid": data["oid"], "commit": commit}
            if upload:
                if repo.package_set.filter(**key).exists():
                    raise duplicate()
                file = files.store(repo, actor.user, upload, "package")
                row = Package.objects.create(**key, **source, kind=kind, file=file)
                return publish(receipt, repo, "Publish package", row)
            if repo.release_set.filter(ref=name).exists():
                raise duplicate()
            row = Release.objects.create(
                **source, author=actor.user, title=data["title"], notes=data["notes"]
            )
            events.capture(repo.pk, "release.published", row.pk, row.commit)
            actions_events.capture_sql_event(
                repo,
                "release",
                "published",
                f"release:{row.pk}:published",
                actor=actor.user,
                ref=f"refs/tags/{row.ref}",
                after_oid=row.oid,
                peeled_commit=row.commit,
                payload={"release_id": row.pk, "tag": row.ref, "title": row.title},
            )
            return publish(receipt, repo, "Publish release", row)


@endpoint("GET", "POST", atomic_read=True, post="can_push")
def releases(request, repo):
    if request.method == "GET":
        return newest(repo.release_set.select_related("author"), cursor(request), publication_data)
    publisher(request.principal)
    receipt, data = submission(request, "tag", "oid", "title", "notes", "visibility")
    return publish_source(request.principal, repo, receipt, data)


@endpoint("GET")
def release_detail(request, repo, release_id):
    return publication_detail(request, repo, release_id=release_id)


@endpoint("GET", "POST", atomic_read=True, post="can_push")
def assets(request, repo, release_id):
    if request.method == "GET":
        release = one(repo.release_set, pk=release_id)
        return newest(
            release.storedfile_set.filter(repo=repo).select_related("author"),
            cursor(request),
            files.file_data,
        )
    actor = request.principal
    publisher(actor)
    receipt, data = files.metadata(request, "visibility")
    upload = files.receive(request, data)
    with transaction.atomic():
        if saved := check_write(actor, repo, receipt, data["visibility"]):
            return saved
        release = one(repo.release_set, pk=release_id)
        if release.storedfile_set.filter(filename=upload.filename).exists():
            raise duplicate()
        row = files.store(repo, actor.user, upload, "asset", release=release)
        return publish(receipt, repo, "Add release asset", row)


@endpoint("GET", "POST", atomic_read=True, post="can_push", packages=True)
def packages(request, repo):
    if request.method == "GET":
        return newest(packages_for(repo), cursor(request), publication_data)
    publisher(request.principal)
    receipt, data = files.metadata(request, "name", "version", "kind", "ref", "oid", "visibility")
    upload = files.receive(request, data)
    return publish_source(request.principal, repo, receipt, data, upload)


@endpoint("GET", packages=True)
def package_detail(request, repo, package_id=None, content=None):
    if not content:
        return publication_detail(request, repo, package_id=package_id)
    with read_snapshot():
        read_access(request.principal, repo)
        fields(request)
        row = one(packages_for(repo), pk=package_id)
    return download(request.principal, repo, row.file)


OVERVIEW_LIMIT = 8 * 1024**2


@endpoint("GET")
def overview(request, repo):
    ref = fields(request, "ref")["ref"]
    with checked_read(request.principal, repo):
        data = root_overview(repo, ref)
        response = JsonResponse(data)
        if (
            len(response.content) > OVERVIEW_LIMIT
            and data["readme"]
            and data["readme"]["kind"] == "text"
        ):
            data["readme"].update(kind="too_large", text=None)
            response = JsonResponse(data)
        if len(response.content) > OVERVIEW_LIMIT:
            raise Limit()
    return response
