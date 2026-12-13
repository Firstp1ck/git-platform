"""Verify and display personal repository discovery and public pins."""

import re
import shlex
from datetime import datetime

from gp_response import is_oid, items, positive, preview, repo_line, repository, safe, tree_entry

ACTIONS = {"library", "recent", "feed", "profile_pins", "pins_show", "pins_set", "overview"}
LIBRARY_PATHS = ("/library", "/library/stars")
PAGE = re.compile(r"[1-9][0-9]{0,8}")
PAGE_SIZE = 25
ROW = {"repo", "stars", "starred", "fork", "languages", "change"}
FILTERS = (
    "q",
    "owner",
    "ownership",
    "role",
    "visibility",
    "kind",
    "language",
    "min_stars",
    "days",
    "sort",
    "page",
)
LANGUAGES = (
    "c",
    "cpp",
    "csharp",
    "go",
    "java",
    "javascript",
    "kotlin",
    "php",
    "python",
    "ruby",
    "rust",
    "shell",
    "swift",
    "typescript",
)
CHANGES = {
    "push": "Branch or tag pushed",
    "merge": "Pull request merged",
    "release": "Release published",
    "issue": "Issue opened",
    "issue_comment": "Issue comment added",
    "pull": "Pull request opened",
    "comment": "Pull request comment added",
    "thread": "Line discussion opened",
    "reply": "Line discussion reply added",
}
WARNING = "Public pins can make your profile, selection and current and future biography visible to anyone."


def filters(args):
    return {key: getattr(args, key) for key in FILTERS if getattr(args, key) is not None}


def count(value):
    return type(value) is int and value >= 0


def library_page(data, params):
    requested = params.get("page", "1")
    if not (
        isinstance(requested, str)
        and PAGE.fullmatch(requested)
        and isinstance(data, dict)
        and data.keys() == {"items", "page", "next", "total", "unknown"}
        and type(data["page"]) is int
        and data["page"] == int(requested)
        and count(data["total"])
        and count(data["unknown"])
        and ("language" in params or data["unknown"] <= data["total"])
        and items(data["items"], lambda row: isinstance(row, dict), limit=PAGE_SIZE)
    ):
        return False
    page, total = data["page"], data["total"]
    if len(data["items"]) != min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE)):
        return False
    if total > page * PAGE_SIZE:
        return type(data["next"]) is int and data["next"] == page + 1
    return data["next"] is None


def estimate(values):
    if values is None:
        return True
    if not items(
        values,
        lambda entry: (
            isinstance(entry, dict)
            and entry.keys() == {"language", "files"}
            and entry["language"] in LANGUAGES
            and positive(entry["files"])
        ),
        limit=len(LANGUAGES),
    ):
        return False
    keys = [(-entry["files"], entry["language"]) for entry in values]
    return (
        keys == sorted(keys)
        and len({entry["language"] for entry in values}) == len(values)
        and sum(entry["files"] for entry in values) <= 50_000
    )


def change_key(row):
    change = row["change"]
    if change is None:
        return (False, row["repo"]["id"])
    if not (
        isinstance(change, dict)
        and change.keys() == {"kind", "at"}
        and change["kind"] in CHANGES
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{3})?Z", change["at"]
        )
    ):
        raise ValueError
    # Serialized times can mask sub-millisecond differences. Keep the host's order on ties.
    return (True, datetime.fromisoformat(change["at"]))


def language_keys(row):
    return {entry["language"] for entry in row["languages"] or []}


def matches(row, params, actor):
    repo = row["repo"]
    if params.get("q", "").lower() not in f"{repo['owner']}/{repo['name']}":
        return False
    if params.get("owner", repo["owner"]) != repo["owner"]:
        return False
    # A scoped credential can reduce an owner's effective role to reader or writer.
    ownership = params.get("ownership", "all")
    if actor and ownership != "all" and (ownership == "mine") != (actor == repo["owner"]):
        return False
    if ownership == "others" and repo["role"] == "owner":
        return False
    if ownership == "mine" and repo["role"] == "visitor":
        return False
    return (
        params.get("role", "all") in ("all", repo["role"])
        and params.get("visibility", "all") in ("all", repo["visibility"])
        and params.get("kind", "all") in ("all", "fork" if row["fork"] else "original")
        and ("language" not in params or params["language"] in language_keys(row))
        and row["stars"] >= int(params.get("min_stars", 0))
        and ("days" not in params or row["change"] is not None)
    )


def default_sort(args):
    return "starred" if args.collection == "stars" else "changed"


def valid_collection(args, data, params):
    rows = data["items"]
    if args.action == "library":
        if not library_page(data, params):
            return False
        if args.language:
            return True
        missing = sum(row["languages"] is None for row in rows)
        return missing <= data["unknown"] <= data["total"] - len(rows) + missing
    if args.action == "recent":
        return (
            data.keys() == {"items", "more"}
            and type(data["more"]) is bool
            and isinstance(rows, list)
            and len(rows) <= 15
            and (not data["more"] or len(rows) == 15)
        )
    signals = data["signals"]
    return (
        data.keys() == {"items", "signals", "unknown_sources", "unknown_candidates"}
        and count(data["unknown_sources"])
        and count(data["unknown_candidates"])
        and items(signals, lambda key: key in LANGUAGES, limit=len(LANGUAGES))
        and signals == sorted(set(signals))
        and isinstance(rows, list)
        and len(rows) <= 25
    )


def valid_repo(repo, args, origin):
    if not repository(repo, args, origin):
        return False
    if not args.identity:
        return True
    scope = args.identity["scope"]
    if scope != "account":
        return (
            args.identity["repo_id"] == repo["id"]
            and repo["role"] in ("reader", "writer")
            and repo["can_collaborate"] == (scope == "write")
        )
    return (args.identity["user"] == repo["owner"]) == (repo["role"] == "owner")


def eligible(args, row, data, params):
    repo = row["repo"]
    actor = args.identity["user"] if args.identity else None
    if args.action == "feed":
        overlap = sorted(language_keys(row).intersection(data["signals"]))
        return (
            repo["visibility"] == "public"
            and repo["role"] != "owner"
            and repo["owner"] != actor
            and not row["starred"]
            and bool(overlap)
            and row["overlap"] == overlap
        )
    if not matches(row, params, actor):
        return False
    member = repo["role"] != "visitor"
    if args.action == "recent":
        return member or row["starred"]
    return row["starred"] if args.collection == "stars" else member


def valid_rows(args, data, origin):
    params = {}
    sort = "changed"
    if args.action == "library":
        params = filters(args)
        sort = args.sort or default_sort(args)
    elif args.action == "recent" and args.q:
        params["q"] = args.q
    if not valid_collection(args, data, params):
        return False
    fields = ROW | {"overlap"} if args.action == "feed" else ROW
    ids = set()
    names = set()
    keys = []
    for row in data["items"]:
        if not (
            isinstance(row, dict)
            and row.keys() == fields
            and valid_repo(row["repo"], args, origin)
            and count(row["stars"])
            and type(row["starred"]) is bool
            and (not row["starred"] or row["stars"] > 0)
            and type(row["fork"]) is bool
            and estimate(row["languages"])
            and eligible(args, row, data, params)
        ):
            return False
        repo = row["repo"]
        name = (repo["owner"], repo["name"])
        ids.add(repo["id"])
        names.add(name)
        key = change_key(row)
        if args.action == "feed":
            key = (len(row["overlap"]), key)
        elif sort == "name":
            key = name
        elif sort == "stars":
            key = (row["stars"], repo["id"])
        keys.append(key)
    # The star IDs that order Stars aren't public.
    return len(ids) == len(names) == len(keys) and (
        sort == "starred" or keys == sorted(keys, reverse=sort != "name")
    )


def pins(args, data, origin):
    if args.action == "pins_show":
        if data.keys() != {"items", "version"} or not (
            count(data["version"]) and data["version"] < 10**18
        ):
            return False
    elif data.keys() != {"items"}:
        return False
    rows = data["items"]
    return items(
        rows,
        lambda repo: valid_repo(repo, args, origin) and repo["visibility"] == "public",
        limit=12,
    ) and len({repo["id"] for repo in rows}) == len(rows)


def overview(data):
    if not (
        data.keys() == {"oid", "items", "readme"}
        and is_oid(data["oid"])
        and items(data["items"], lambda entry: tree_entry(entry, strict=True))
    ):
        return False
    entries = {entry["name"]: entry["kind"] for entry in data["items"]}
    if len(entries) != len(data["items"]):
        return False
    preferred = ("README.md", "README", "README.txt")
    ranks = {name.lower(): i for i, name in enumerate(preferred)}
    candidates = [
        (kind != "blob", name not in preferred, ranks[name.lower()], name)
        for name, kind in entries.items()
        if name.isascii() and name.lower() in ranks
    ]
    readme = data["readme"]
    if not candidates:
        return readme is None
    unsupported, _, _, name = min(candidates)
    if not (
        isinstance(readme, dict)
        and readme.keys() == {"name", "kind", "text"}
        and readme["name"] == name
    ):
        return False
    if unsupported:
        return readme["kind"] == "unsupported" and readme["text"] is None
    if readme["kind"] == "unavailable":
        return readme["text"] is None
    return preview(readme) and (readme["text"] is None or "\0" not in readme["text"])


def validate(args, data, origin):
    if not isinstance(data, dict):
        return False
    try:
        if args.identity and args.identity["repo_id"] is not None:
            if args.action in ("feed", "pins_show", "pins_set"):
                return False
            if args.action == "overview" and args.id != args.identity["repo_id"]:
                return False
        if args.action == "pins_set":
            return data.keys() == {"ok"} and data["ok"] is True
        if args.action in ("profile_pins", "pins_show"):
            return pins(args, data, origin)
        if args.action == "overview":
            return overview(data)
        return valid_rows(args, data, origin)
    except (KeyError, TypeError, ValueError):
        return False


def command(args, action):
    account = f" --account {args.account}" if args.account else ""
    guest = " --anonymous" if args.anonymous else ""
    return f"gp{account}{guest} {action}"


def hint(args, status, code):
    if args.action == "pins_set":
        if status == 409:
            return f" Compare the current order with {command(args, 'pins show')} before editing again."
        if status == 400 and code == "invalid_input" and not args.clear and not args.confirm_public:
            return f" {WARNING} To publish the first pin, use --confirm-public."
    if status == 403 and args.action in ("feed", "pins_show", "pins_set"):
        return " Use an unrestricted account token."
    if status != 404 or code != "not_found":
        return ""
    if args.action == "profile_pins":
        check = command(args, f"profile show {args.user}")
        return f" The person may be missing or hidden, or this host may lack pins. Check {check}."
    detail = " This host may need an upgrade."
    if args.action == "library":
        legacy = "starred" if args.collection == "stars" else "repo list"
        return detail + f" For the unfiltered list use {command(args, legacy)}."
    if args.action == "overview":
        return detail + f" Try {command(args, 'tree')} {args.id} --ref={shlex.quote(args.ref)}."
    if args.action == "recent":
        return detail + f" Try {command(args, 'repo list')} and {command(args, 'starred')}."
    if args.action == "feed":
        return detail + f" Try {command(args, 'explore')}."
    return detail


def row_lines(row):
    yield repo_line(row["repo"])
    star = "starred" if row["starred"] else "not starred"
    kind = "fork" if row["fork"] else "original"
    change = row["change"]
    event = f"{CHANGES[change['kind']]} at {change['at']}" if change else "Last change unknown"
    yield f"  {event}  Stars: {row['stars']} ({star})  {kind}"
    if row["languages"] is None:
        estimate = "unknown"
    else:
        estimate = ", ".join(f"{e['language']} ({e['files']})" for e in row["languages"]) or "none"
    yield f"  Languages by filename: {estimate}"
    if "overlap" in row:
        yield "  Shared with your public projects: " + ", ".join(row["overlap"])


def human(args, data):
    if args.action == "pins_set":
        return "Pins saved."
    rows = data["items"]
    if args.action in ("pins_show", "profile_pins"):
        lines = []
        if args.action == "pins_show":
            lines.append(f"Version: {data['version']}  Slots remaining: {12 - len(rows)}")
        lines.extend(repo_line(repo) for repo in rows)
        if not rows:
            lines.append("No public pins.")
        return "\n".join(lines)
    if args.action == "overview":
        lines = [f"Commit {data['oid']}"]
        readme = data["readme"]
        if readme is None:
            lines.append("No README.")
        elif readme["kind"] == "text":
            lines.extend([readme["name"], safe(readme["text"], multiline=True)])
        else:
            lines.append(f"{readme['name']}  No preview ({readme['kind']}).")
        lines.append("Files" if rows else "Empty tree.")
        lines.extend(f"{entry['kind']}  {safe(entry['name'])}" for entry in rows)
        return "\n".join(lines)

    lines = []
    if args.action == "library":
        params = filters(args)
        params.pop("page", None)
        flags = " ".join(f"--{k.replace('_', '-')}={shlex.quote(v)}" for k, v in params.items())
        lines.append(
            f"Page: {data['page']}  Matches: {data['total']}  Sort: {args.sort or default_sort(args)}"
        )
        lines.append(f"Unknown language estimates: {data['unknown']}")
        if flags:
            lines.append(f"Options: {flags}")
        if not rows:
            if data["total"]:
                lines.append("Page beyond the last match.")
            elif params.keys() - {"sort"}:
                lines.append("No matching repositories.")
            else:
                lines.append(
                    "No starred repositories." if args.collection == "stars" else "No repositories."
                )
    elif args.action == "feed":
        lines.append(
            "Languages in your public repositories: " + (", ".join(data["signals"]) or "none known")
        )
        lines.append(
            f"Unknown language estimates: {data['unknown_sources']} sources, {data['unknown_candidates']} candidates"
        )
        if not rows:
            lines.append(f"No suggestions. Try {command(args, 'explore')}.")
    elif not rows:
        lines.append("No matching repositories." if args.q else "No recent repositories.")
    for row in rows:
        lines.extend(row_lines(row))
    if args.action == "library" and data["next"] is not None:
        base = command(args, f"library {args.collection}")
        lines.append(f"Next page: {base} {flags + ' ' if flags else ''}--page {data['next']}")
    if args.action == "recent" and data["more"]:
        lines.append(f"Search all memberships and stars with {command(args, 'recent')} --q TEXT.")
    return "\n".join(lines)
