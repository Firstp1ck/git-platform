import re
from uuid import UUID

from django.db import transaction

from . import events
from .access import reauthorize
from .browse import decode, preview, refs, validate_path
from .errors import (
    FILE_LIMIT,
    LIST_LIMIT,
    Limit,
    Problem,
    invalid,
    missing,
    missing_path,
)
from .git import git
from .inbox import notify
from .models import Comment, Pull

DIFF = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")


def comparison(repo, base, head, *, creating=False, pins=None):
    tips = refs(repo, base, head)
    unavailable = Problem(409, "comparison_unavailable", "A branch or common ancestor is missing.")
    if base not in tips or head not in tips:
        if creating:
            raise Problem(404, "ref_not_found", "Branch not found.")
        raise unavailable
    if pins and (pins["base_oid"] != tips[base] or pins["head_oid"] != tips[head]):
        raise Problem(409, "revision_changed", "The branches changed. Refresh the comparison.")
    ancestor = git("merge-base", tips[base], tips[head], repo=repo, missing_ok=True)
    if not ancestor:
        raise invalid("Branches need a common ancestor.") if creating else unavailable
    return {
        "base_oid": tips[base],
        "head_oid": tips[head],
        "merge_base_oid": ancestor.decode("ascii").strip(),
    }


def changes(repo, revision, *, path=None, deadline=None):
    pathspecs = (path,) if path is not None else ()
    data = git(
        *DIFF,
        "--raw",
        "-z",
        revision["merge_base_oid"],
        revision["head_oid"],
        "--",
        *pathspecs,
        repo=repo,
        deadline=deadline,
    )
    if data.count(b"\0") > 2 * FILE_LIMIT:
        raise Limit()
    fields = data.split(b"\0")[:-1]
    return {
        decode(entry_path): meta[1:].split()
        for meta, entry_path in zip(fields[::2], fields[1::2], strict=True)
    }


def reviewed(repo, pull, fields):
    for name in ("base_oid", "head_oid"):
        if not re.fullmatch("[a-f0-9]{40}", fields[name]):
            raise invalid("Expected full commit IDs.")
    revision = comparison(repo, pull.base, pull.head)
    if any(fields[name] != revision[name] for name in ("base_oid", "head_oid")):
        raise Problem(409, "revision_changed", "The branches changed. Refresh the comparison.")
    return revision


def patch(repo, pull, fields):
    revision = reviewed(repo, pull, fields)
    return revision_patch(repo, revision, fields["path"])


def revision_patch(repo, revision, path):
    if (
        not path
        or len(path.encode()) > 16384
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise missing_path()
    return file_patch(repo, revision, path, changes(repo, revision, path=path))


def file_patch(repo, revision, path, files, *, deadline=None):
    if path not in files:
        raise missing_path()
    validate_path(path)
    old, new, _, _, status = files[path]
    if {old, new} - {b"000000", b"100644", b"100755"}:
        return {"kind": "unsupported", "text": None}
    # When a file replaces a directory (or vice versa), even a literal
    # pathspec also matches its descendants. Those have the opposite status.
    filters = []
    if any(other.startswith(path + "/") for other in files):
        filters.append("--diff-filter=" + status.decode("ascii"))
    return preview(
        *DIFF,
        "--unified=3",
        *filters,
        revision["merge_base_oid"],
        revision["head_oid"],
        "--",
        path,
        repo=repo,
        patch=True,
        deadline=deadline,
    )


def get_pull(repo, number, *, lifecycle=False):
    try:
        # A write may reconcile an interrupted merge after looking up its author.
        rows = Pull.objects.select_related("author")
        if lifecycle:
            rows = rows.select_related("lifecycle")
        return rows.get(repo=repo, number=number)
    except Pull.DoesNotExist:
        raise missing() from None


def replay(model, author, fields):
    previous = model.objects.filter(author=author, request_id=fields["request_id"]).first()
    if previous and any(getattr(previous, key) != value for key, value in fields.items()):
        raise Problem(
            409, "request_id_conflict", "That request ID was already used for another submission."
        )
    return previous


def validate_pull(fields):
    if not fields["title"].strip() or len(fields["title"]) > 200:
        raise invalid("Enter a title of 1–200 characters.")
    if fields["base"] == fields["head"]:
        raise invalid("Choose different branches.")
    if len(fields["body"]) > 16000:
        raise invalid("Use at most 16,000 characters.")


def validate_submission(repo, fields, pull):
    if pull is None:
        validate_pull(fields)
        revision = comparison(repo, fields["base"], fields["head"], creating=True)
        if not changes(repo, revision):
            raise invalid("The comparison has no changes.")
    else:
        if len(fields["body"]) > 16000:
            raise invalid("Use at most 16,000 characters.")
        if not fields["body"].strip():
            raise invalid("Enter a nonblank comment.")
        reviewed(repo, pull, fields)


def create_pull(repo, author, *, declared=False, **fields):
    count = repo.pull_set.count()
    if count >= LIST_LIMIT:
        raise Limit()
    saved = Pull.objects.create(author=author, repo=repo, number=count + 1, **fields)
    notify(repo, "pull", saved, saved)
    if not declared:
        events.capture(repo.pk, "pull.opened", saved.number)
    return saved


def submit(repo, actor, fields, number=None):
    try:
        fields["request_id"] = UUID(fields["request_id"])
    except ValueError:
        raise invalid("Expected a UUID request ID.") from None
    author = actor.user
    model = Pull if number is None else Comment
    capability = "can_push" if model is Pull else "can_collaborate"
    with transaction.atomic():
        repo = reauthorize(actor, repo, capability)
        pull = None
        if model is Pull:
            fields["repo_id"] = repo.pk
        else:
            pull = Pull.objects.filter(repo=repo, number=number).first()
            fields["pull_id"] = pull.pk if pull else None
        previous = replay(model, author, fields)
        if previous:
            return previous
        if model is Comment and pull is None:
            raise missing()
    try:
        validate_submission(repo, fields, pull)
    except Problem:
        # A concurrent submission may have committed before a push made
        # these tips stale. Its saved result takes precedence over the error.
        with transaction.atomic():
            reauthorize(actor, repo, capability)
            previous = replay(model, author, fields)
            if previous:
                return previous
        raise

    # BEGIN IMMEDIATE serializes allocation with the second replay check.
    # Keep the potentially slow Git reads outside SQLite's writer lock.
    with transaction.atomic():
        repo = reauthorize(actor, repo, capability)
        previous = replay(model, author, fields)
        if previous:
            return previous
        if model is Pull:
            fields.pop("repo_id")
            return create_pull(repo, author, **fields)
        if Comment.objects.filter(pull_id=fields["pull_id"]).count() >= LIST_LIMIT:
            raise Limit()
        saved = model.objects.create(author=author, **fields)
        notify(repo, "comment", pull, saved)
        return saved
