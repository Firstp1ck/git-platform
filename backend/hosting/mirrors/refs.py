"""Branch selection and whole-batch planning against a verified baseline."""

import hashlib
import re

from ..errors import LIST_LIMIT, Limit
from .connections import canonical

HEADS = "refs/heads/"
TAGS = "refs/tags/"
ZERO = "0" * 40


class Stop(Exception):
    def __init__(self, result, changes=()):
        super().__init__(result)
        self.result = result
        self.changes = list(changes)


def valid(name):
    return (
        not re.search(r"[\x00-\x20\x7f-\x9f~^:?*\[\\]", name)
        and ".." not in name
        and "@{" not in name
        and not name.endswith(".")
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in name.split("/")
        )
    )


def validate(ref):
    if not ref.startswith((HEADS, TAGS)) or not valid(ref):
        raise Stop("remote_error")
    if len(ref.split("/", 2)[2].encode()) > 255:
        raise Limit()


def selected(link, refs):
    return {
        ref: oid
        for ref, oid in refs.items()
        if (
            ref.startswith(HEADS)
            and (not link.branches or ref[len(HEADS) :] in link.branches)
            or link.tags
            and ref.startswith(TAGS)
        )
    }


def authority(link):
    return {
        name: getattr(link, name)
        for name in (
            "id",
            "repo_id",
            "owner_id",
            "mode",
            "mode_version",
            "visibility_version",
            "store",
            "direction",
            "policy",
            "branches",
            "tags",
            "interval",
            "on_push",
            "remote",
            "url",
            "revision",
        )
    }


def digest(plan):
    return hashlib.sha256(canonical(plan)).hexdigest()


def plan(link, source, destination, default, ancestor, protected):
    exact = link.policy == "exact"
    saved = link.baseline or {}
    if exact and link.baseline is None and destination:
        raise Stop("not_empty")
    if any(HEADS + name not in source and HEADS + name not in saved for name in link.branches):
        raise Stop("missing_source")
    names = sorted(source.keys() | saved.keys())
    if len(canonical(names)) > 1024**2:
        raise Limit()
    before = {name: destination.get(name) for name in names}
    after = {name: source.get(name) for name in names}
    changes = []
    failure = None
    for ref in names:
        old, new = before[ref], after[ref]
        if old == new:
            continue
        branch = ref.startswith(HEADS)
        if ref in protected:
            action = "conflict"
            failure = "protected"
        elif link.baseline is not None and old != saved.get(ref):
            action = "conflict"
        elif old is None:
            action = "create"
        elif new is None:
            if not exact or not source:
                action = "conflict"
            elif branch and (not default or ref in (HEADS + "main", default)):
                action = "conflict"
                failure = "protected"
            else:
                action = "delete"
        elif branch and ancestor(old, new):
            action = "advance"
        elif exact and saved.get(ref) == old:
            action = "rewrite"
        else:
            action = "conflict"
        if action == "conflict" and not failure:
            failure = "conflict"
        changes.append(dict(ref=ref, before=old, after=new, action=action))
    if failure:
        raise Stop(failure, changes)
    # Do not publish a batch whose result would exceed our verification limit.
    if len(destination.keys() - after.keys()) + len(source) > LIST_LIMIT:
        raise Limit()
    return dict(
        authority=authority(link), before=before, after=after, default=default, changes=changes
    )
