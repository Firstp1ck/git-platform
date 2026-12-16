"""Repository variables for the Actions `vars` context.

Variables follow GitHub's rules: names of letters, digits and underscores that do not start with a
digit or `GITHUB_`, compared case-insensitively (stored upper-cased); values of at most 48 KiB;
at most 500 per repository; and at most 256 KiB in one run, keeping the variables that fit in
alphabetical order. Values are configuration and appear unmasked in logs, so members may read
them; only administrators write. Each attempt snapshots the variables when its graph starts.
"""

import re

from django.db.models import F
from django.utils import timezone

from ..errors import Problem, invalid, missing
from ..membership import log
from ..models import (
    ACTION_VARIABLE_NAME_LENGTH,
    ACTION_VARIABLE_VALUE_BYTES,
    ACTION_VARIABLES_PER_REPO,
    ActionSettingsClock,
    ActionVariable,
)

RUN_BYTES = 256 * 1024
# The route accepts any spelling `canonical_name` can judge; it answers 400 for the rest.
ROUTE_NAME = rf"[A-Za-z0-9_]{{1,{ACTION_VARIABLE_NAME_LENGTH}}}"
_NAME = re.compile(rf"[A-Za-z_][A-Za-z0-9_]{{0,{ACTION_VARIABLE_NAME_LENGTH - 1}}}\Z")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,9})\Z")


def canonical_name(name):
    """The stored form of a variable name; 400 if GitHub would refuse it."""
    if not _NAME.match(name) or name.upper().startswith("GITHUB_"):
        raise invalid(
            "Variable names use letters, digits and underscores, start with a letter or underscore, "
            f"hold at most {ACTION_VARIABLE_NAME_LENGTH} characters and do not start with GITHUB_."
        )
    return name.upper()


def _version(text):
    if not _VERSION.match(text):
        raise invalid("Expected the variable's current version, or 0 to create it.")
    return int(text)


def _conflict():
    return Problem(
        409,
        "actions_variable_conflict",
        "The variable changed since that version; reload it and retry.",
    )


def next_revision(repo):
    """Take the repository's next Actions settings revision. Run inside the write transaction."""
    clock, created = ActionSettingsClock.objects.get_or_create(repo=repo, defaults={"revision": 1})
    if not created:
        ActionSettingsClock.objects.filter(pk=clock.pk).update(revision=F("revision") + 1)
        clock.refresh_from_db(fields=["revision"])
    return clock.revision


def serialize(row, *, value=False):
    data = {
        "name": row.name,
        "version": row.version,
        "size": len(row.value.encode()),
        "updated_at": row.updated_at,
        "updated_by": row.updated_by.username,
    }
    if value:
        data["value"] = row.value
    return data


def listing(repo):
    rows = ActionVariable.objects.filter(repo=repo).select_related("updated_by").order_by("name")
    return {"items": [serialize(row) for row in rows]}


def detail(repo, name):
    row = ActionVariable.objects.filter(repo=repo, name=canonical_name(name)).select_related("updated_by").first()
    if row is None:
        raise missing()
    return serialize(row, value=True)


def write(repo, user, name, value, version):
    """Create the variable (`version` "0") or replace the value of its current `version`.

    Run inside the request's write transaction. The new version is the repository's next settings
    revision, so versions rise but skip values. Returns the name and the new version only, so the
    stored receipt never holds the value.
    """
    name, expected = canonical_name(name), _version(version)
    if not value or len(value.encode()) > ACTION_VARIABLE_VALUE_BYTES:
        raise invalid(f"Variable values hold 1 to {ACTION_VARIABLE_VALUE_BYTES} bytes.")
    now = timezone.now()
    row = ActionVariable.objects.filter(repo=repo, name=name).first()
    if expected == 0:
        if row is not None:
            raise _conflict()
        if ActionVariable.objects.filter(repo=repo).count() >= ACTION_VARIABLES_PER_REPO:
            raise Problem(
                409,
                "actions_variable_limit",
                f"A repository holds at most {ACTION_VARIABLES_PER_REPO} variables.",
            )
        row = ActionVariable.objects.create(
            repo=repo,
            name=name,
            value=value,
            version=next_revision(repo),
            updated_by=user,
            created_at=now,
            updated_at=now,
        )
        log(repo, user, "Create Actions variable", name)
    else:
        if row is None or row.version != expected:
            raise _conflict()
        revision = next_revision(repo)
        updated = ActionVariable.objects.filter(pk=row.pk, version=expected).update(
            value=value, version=revision, updated_by=user, updated_at=max(now, row.updated_at)
        )
        if updated != 1:
            raise _conflict()
        row.version = revision
        log(repo, user, "Update Actions variable", name)
    return {"name": name, "version": row.version}


def delete(repo, user, name, version):
    """Delete the variable at its current `version`. Run inside the request's write transaction."""
    name, expected = canonical_name(name), _version(version)
    deleted, _ = ActionVariable.objects.filter(repo=repo, name=name, version=expected).delete()
    if deleted != 1:
        raise _conflict()
    log(repo, user, "Delete Actions variable", name)
    return {"name": name, "deleted": True}


def snapshot(repo):
    """The `vars` context of a new attempt: names to values, alphabetically, until the next
    variable would pass 256 KiB of names and values together."""
    out, used = {}, 0
    rows = ActionVariable.objects.filter(repo=repo).order_by("name").values_list("name", "value")
    # Streamed, so variables past the cut-off are never all held in memory at once.
    for name, value in rows.iterator(chunk_size=16):
        used += len(name.encode()) + len(value.encode())
        if used > RUN_BYTES:
            break
        out[name] = value
    return out
