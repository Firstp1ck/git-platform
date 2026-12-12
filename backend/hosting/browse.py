from .errors import (
    LIST_LIMIT,
    PREVIEW_LIMIT,
    Limit,
    Problem,
    bounded,
    invalid,
    missing_path,
)
from .git import git


def decode(value):
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        raise invalid("This repository contains unsupported non-UTF-8 names.") from None


def refs(repo, *names):
    for name in names:
        if (
            not name
            or len(name.encode()) > 4096
            or git("check-ref-format", f"refs/heads/{name}", missing_ok=True) is None
        ):
            raise invalid("Expected a branch name.")
    output = git(
        "for-each-ref",
        "--format=%(refname:strip=2)%00%(objectname)",
        *(["refs/heads/" + name for name in names] or [f"--count={LIST_LIMIT + 1}", "refs/heads/"]),
        repo=repo,
    )
    result = {}
    for row in output.split(b"\n"):
        if row:
            name, oid = row.split(b"\0")
            if not names or decode(name) in names:
                result[decode(name)] = oid.decode("ascii")
    return result


def branches(repo):
    return [{"name": name, "oid": oid} for name, oid in bounded(refs(repo)).items()]


def validate_path(path):
    if len(path.encode()) > 16384 or any(part in ("", ".", "..") for part in path.split("/")):
        raise invalid("Expected a repository-relative path.")


def entries(repo, oid, *paths):
    data = git("ls-tree", "-z", oid, "--", *paths, repo=repo)
    if data.count(b"\0") > LIST_LIMIT:
        raise Limit()
    for row in data.rstrip(b"\0").split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, _, object_id = meta.split()
            kind = {b"040000": "tree", b"100644": "blob", b"100755": "blob"}.get(
                mode, "unsupported"
            )
            yield decode(path), kind, object_id.decode("ascii")


def preview(*args, repo, patch=False):
    try:
        data = git(*args, repo=repo, limit=PREVIEW_LIMIT)
    except Limit:
        return {"kind": "too_large", "text": None}
    if b"\0" in data or (patch and b"\nBinary files " in data):
        return {"kind": "binary", "text": None}
    try:
        return {"kind": "text", "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"kind": "unsupported", "text": None}


def browse(repo, ref, path, view):
    tip = refs(repo, ref).get(ref)
    if not tip:
        raise Problem(404, "ref_not_found", "Branch not found.")
    kind, oid = "tree", tip
    if path:
        validate_path(path)
        entry = next(entries(repo, tip, path), None)
        if not entry or entry[0] != path:
            raise missing_path()
        _, kind, oid = entry
    if view == "blob" and kind == "unsupported":
        return {"oid": tip, "kind": "unsupported", "text": None}
    if kind != view:
        raise missing_path()
    if view == "blob":
        return {"oid": tip, **preview("cat-file", "blob", oid, repo=repo)}
    items = []
    for name, kind, _ in entries(repo, oid):
        items.append({"name": name, "kind": kind})
    return {"oid": tip, "items": items}
