"""Literal path policy, applied to complete trees, independent of Git pathspecs."""

from ..browse import decode, is_safe_branch, validate_path
from ..errors import LIST_LIMIT, Limit, Problem, invalid
from .storage import run

PREFIX = "gp-review-"
TITLE = "Update shared files"
IDENTITY = "Git Platform <publish@localhost>"


def conflict(message="Review the branch and file selection."):
    return Problem(409, "policy_conflict", message)


def branch(value, *, public=False):
    if not is_safe_branch(value) or value == "HEAD" or (public and value.startswith(PREFIX)):
        raise invalid("Choose an exact, supported branch.")
    return value


def path_name(path):
    validate_path(path)
    if not path.isprintable() or any(p.lower() == ".git" for p in path.split("/")) or "\\" in path:
        raise invalid("Choose a printable Git path.")


def names(values, *, empty=False):
    if (
        not isinstance(values, list)
        or (not empty and not values)
        or any(not isinstance(item, str) or not item.isprintable() or not item for item in values)
        or len(set(values)) != len(values)
    ):
        raise invalid()
    if len(values) > LIST_LIMIT:
        raise Limit()


def validate_paths(paths, *, empty=False):
    names(paths, empty=empty)
    for path in paths:
        path_name(path.removesuffix("/"))
        if any(c in path for c in "*?[]"):
            raise invalid("Wildcards are not supported.")
        if any(path != other and matches(path, [other]) for other in paths):
            raise conflict("Selections overlap.")


def matches(path, paths):
    return any(path == item or (item.endswith("/") and path.startswith(item)) for item in paths)


def tree(path, commit):
    if not commit:
        return {}
    raw = run(path, "ls-tree", "-rz", "--full-tree", commit)
    if raw.count(b"\0") > 50000:
        raise Limit()
    result = {}
    for entry in raw.split(b"\0")[:-1]:
        header, _, name = entry.partition(b"\t")
        mode, kind, blob = header.decode("ascii").split()
        key = decode(name)
        path_name(key)
        if mode not in ("100644", "100755") or kind != "blob":
            raise conflict("Only regular files are supported.")
        result[key] = (mode, blob)
    return result


def selected(entries, paths):
    return {key: value for key, value in entries.items() if matches(key, paths)}


def text(path, blob):
    body = run(path, "cat-file", "blob", blob)
    if b"\0" in body:
        raise conflict("Only text can be published.")
    try:
        body.decode("utf-8")
    except UnicodeError:
        raise conflict("Only UTF-8 text can be published.") from None
    return body


def changed(old, new):
    return {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}


def review_baseline(private, public, source, target, paths):
    left = selected(tree(private, source), paths)
    right = selected(tree(public, target), paths)
    if left != right:
        raise conflict("Different baseline: " + ", ".join(sorted(changed(left, right))[:20]))
    if len(left) > LIST_LIMIT:
        raise Limit()
    for _, blob in set(left.values()):
        text(private, blob)
    return sorted(left)
