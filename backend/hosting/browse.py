import re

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
        raise invalid("This repository contains unsupported non-UTF-8 data.") from None


# Strictly valid ASCII branch names that satisfy git-check-ref-format(1) without spawning git.
_SAFE_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_+-]*(?:\.[A-Za-z0-9_+-]+)*"
_SAFE_BRANCH = re.compile(rf"^{_SAFE_SEGMENT}(?:/{_SAFE_SEGMENT})*\Z")


def is_safe_branch(name):
    return (
        bool(name)
        and len(name) <= 255
        and bool(_SAFE_BRANCH.fullmatch(name))
        and not name.endswith(".lock")
        and ".lock/" not in name
    )


def refs(repo, *names):
    for name in names:
        if not is_safe_branch(name) and (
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
    # Git also returns descendants of a requested ref. Ignore their
    # bytes before decoding so unrelated names cannot mask a missing tip.
    wanted = {name.encode() for name in names}
    result = {}
    for row in output.split(b"\n"):
        if row:
            name, oid = row.split(b"\0")
            if not wanted or name in wanted:
                result[decode(name)] = oid.decode("ascii")
    return result


def branches(repo):
    return [{"name": name, "oid": oid} for name, oid in bounded(refs(repo)).items()]


def validate_path(path):
    if len(path.encode()) > 16384 or any(part in ("", ".", "..") for part in path.split("/")):
        raise invalid("Expected a repository-relative path.")


def entries(repo, oid, *paths, deadline=None):
    data = git("ls-tree", "-z", oid, "--", *paths, repo=repo, deadline=deadline)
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


def preview(*args, repo, patch=False, deadline=None):
    try:
        data = git(*args, repo=repo, limit=PREVIEW_LIMIT, deadline=deadline)
    except Limit:
        return {"kind": "too_large", "text": None}
    if b"\0" in data or (patch and b"\nBinary files " in data):
        return {"kind": "binary", "text": None}
    try:
        return {"kind": "text", "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"kind": "unsupported", "text": None}


def branch_tip(repo, ref):
    tip = refs(repo, ref).get(ref)
    if not tip:
        raise Problem(404, "ref_not_found", "Branch not found.")
    return tip


def browse(repo, ref, path, view):
    return browse_commit(repo, branch_tip(repo, ref), path, view)


def browse_commit(repo, tip, path, view, *, deadline=None):
    kind, oid = "tree", tip
    if path:
        validate_path(path)
        entry = next(entries(repo, tip, path, deadline=deadline), None)
        if not entry or entry[0] != path:
            raise missing_path()
        _, kind, oid = entry
    if view == "blob" and kind == "unsupported":
        return {"oid": tip, "kind": "unsupported", "text": None}
    if kind != view:
        raise missing_path()
    if view == "blob":
        return {"oid": tip, **preview("cat-file", "blob", oid, repo=repo, deadline=deadline)}
    items = []
    for name, kind, _ in entries(repo, oid, deadline=deadline):
        items.append({"name": name, "kind": kind})
    return {"oid": tip, "items": items}


def validate_query(q):
    if not q.strip() or len(q) > 200 or "\r" in q or "\n" in q:
        raise invalid("Use a single nonblank line of at most 200 characters.")


def search(repo, ref, q):
    validate_query(q)
    tip = branch_tip(repo, ref)
    return {"oid": tip, "items": matches(repo, tip, q)}


def matches(repo, tip, q, *, mode="literal", deadline=None):
    flags = {"literal": ["-F"], "symbol": ["-F", "-w"], "regex": ["-E"]}
    output = git(
        "grep",
        "--threads=1",
        "--no-color",
        "--no-textconv",
        "-I",
        *flags[mode],
        "-n",
        "-z",
        "-e",
        q,
        tip,
        "--",
        repo=repo,
        limit=PREVIEW_LIMIT,
        missing_ok=True,
        deadline=deadline,
    )
    items = []
    if output:
        # -z terminates both the path and the line number. Only the text
        # ends with LF, since a path can itself contain LF and colons.
        prefix = tip.encode() + b":"
        offset = 0
        while offset < len(output):
            if len(items) >= 200:
                raise Limit()
            path_end = output.index(b"\0", offset)
            line_end = output.index(b"\0", path_end + 1)
            end = output.index(b"\n", line_end + 1)
            path = output[offset:path_end].removeprefix(prefix)
            items.append(
                {
                    "path": decode(path),
                    "line": int(output[path_end + 1 : line_end]),
                    "text": decode(output[line_end + 1 : end]),
                }
            )
            offset = end + 1
    return items


README_NAMES = ("README.md", "README", "README.txt")


def overview(repo, ref):
    tip = branch_tip(repo, ref)
    rows = []
    candidates = []
    for name, kind, oid in entries(repo, tip):
        rows.append({"name": name, "kind": kind})
        for index, exact in enumerate(README_NAMES):
            if name.isascii() and name.lower() == exact.lower():
                candidates.append((kind != "blob", name != exact, index, name, oid))
    readme = None
    if candidates:
        unsupported, _, _, name, oid = min(candidates)
        readme = {"name": name, "kind": "unsupported", "text": None}
        if not unsupported:
            try:
                readme.update(preview("cat-file", "blob", oid, repo=repo))
            except (Problem, OSError):
                readme["kind"] = "unavailable"
    return {"oid": tip, "items": rows, "readme": readme}
