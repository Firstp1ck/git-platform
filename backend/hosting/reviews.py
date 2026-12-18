import re
from uuid import UUID

from django.db import transaction

from . import events
from . import proposal_store as store
from .actions import events as actions_events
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
from .participation import require_comment, visibility_changed
from .publication import locked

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


def changes(repo, revision, *, path=None, deadline=None, env=None):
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
        env=env,
    )
    if data.count(b"\0") > 2 * FILE_LIMIT:
        raise Limit()
    fields = data.split(b"\0")[:-1]
    return {
        decode(entry_path): meta[1:].split()
        for meta, entry_path in zip(fields[::2], fields[1::2], strict=True)
    }


def pull_comparison(repo, pull):
    if not pull.external:
        return comparison(repo, pull.base, pull.head)
    with locked(repo) as work:
        result = work.comparison(pull)
    if result is None:
        raise Problem(409, "comparison_unavailable", "A branch or common ancestor is missing.")
    return result


def reviewed(repo, pull, fields):
    for name in ("base_oid", "head_oid"):
        if not re.fullmatch("[a-f0-9]{40}", fields[name]):
            raise invalid("Expected full commit IDs.")
    revision = pull_comparison(repo, pull)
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


def validate_pull(fields, *, external=False):
    if not fields["title"].strip() or len(fields["title"]) > 200:
        raise invalid("Enter a title of 1–200 characters.")
    if not external and fields["base"] == fields["head"]:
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


def create_pull(repo, author, *, declared=False, emit_action_event=True, **fields):
    count = repo.pull_set.count()
    if count >= LIST_LIMIT:
        raise Limit()
    saved = Pull.objects.create(author=author, repo=repo, number=count + 1, **fields)
    notify(repo, "pull", saved, saved)
    if not declared:
        events.capture(repo.pk, "pull.opened", saved.number)
        if emit_action_event and not saved.external:
            actions_events.capture_sql_event(
                repo,
                "pull_request",
                "opened",
                f"pull:{saved.pk}:opened",
                actor=author,
                ref=f"refs/heads/{saved.base}",
                pull_number=saved.number,
                pull_generation=1,
                payload={"number": saved.number, "base": saved.base, "head": saved.head, "external": False},
            )
    return saved


def submit(repo, actor, fields, number=None):
    try:
        fields["request_id"] = UUID(fields["request_id"])
    except ValueError:
        raise invalid("Expected a UUID request ID.") from None
    author = actor.user
    if number is not None:

        def previous(pull):
            fields["pull_id"] = pull.pk if pull else None
            return replay(Comment, author, fields)

        def commit(current, pull, _):
            if pull.comment_set.count() >= LIST_LIMIT:
                raise Limit()
            saved = Comment.objects.create(author=author, **fields)
            notify(current, "comment", pull, saved)
            actions_events.capture_sql_event(
                current,
                "issue_comment",
                "created",
                f"pull_comment:{saved.pk}",
                actor=author,
                pull_number=pull.number,
                payload={"pull_number": pull.number, "comment_id": saved.pk},
            )
            return saved

        return comment_write(
            actor,
            repo,
            number,
            previous,
            lambda pull: validate_submission(repo, fields, pull),
            commit,
        )

    fields["repo_id"] = repo.pk
    with transaction.atomic():
        repo = reauthorize(actor, repo, "can_push")
        if previous := replay(Pull, author, fields):
            return previous
    failure = None
    try:
        validate_submission(repo, fields, None)
    except Problem as error:
        failure = error
    with transaction.atomic():
        repo = reauthorize(actor, repo, "can_push")
        if previous := replay(Pull, author, fields):
            return previous
        if failure:
            raise failure
        fields.pop("repo_id")
        return create_pull(repo, author, **fields)


def comment_write(actor, repo, number, previous, prepare, commit):
    """Both replay families share the same PR-specific authority and final pin check."""

    def access():
        current = reauthorize(actor, repo, None)
        pull = Pull.objects.filter(repo=current, number=number).first()
        require_comment(actor, current, pull)
        saved = previous(pull)
        if not saved and not pull:
            raise missing()
        return current, pull, saved

    with transaction.atomic():
        snapshot, pull, saved = access()
        if saved:
            return saved
        pin = store.current(pull)
        if not pin and not prepare:
            return commit(snapshot, pull, None)
    failure = None
    try:
        if prepare:
            verified = prepare(pull)
        else:
            with locked(snapshot) as work:
                if store.inspect_ref(work, pin.ref) != pin.head_oid:
                    raise Problem(
                        409, "comparison_unavailable", "The published revision is unavailable."
                    )
            verified = None
    except (OSError, Problem) as error:
        failure = error
    with transaction.atomic():
        current, pull, saved = access()
        if saved:
            return saved
        if current.visibility_version != snapshot.visibility_version:
            raise visibility_changed()
        if failure:
            raise failure
        if pin and store.current(pull) != pin:
            raise Problem(409, "revision_changed", "Refresh the comparison.")
        return commit(current, pull, verified)
