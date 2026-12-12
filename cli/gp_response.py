"""Validate complete API responses before rendering any repository data."""

import re
import uuid
from datetime import datetime, timedelta


def is_oid(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", value)
    )


def positive(value):
    return type(value) is int and 0 < value < 10**18


def name(value):
    return isinstance(value, str) and bool(value)


def slug(value):
    return name(value) and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value))


def items(values, check, limit=1000):
    return isinstance(values, list) and len(values) <= limit and all(map(check, values))


CAPABILITIES = ("can_collaborate", "can_push", "can_administer", "can_request_access")
REPO = {"id", "owner", "name", "role", "visibility", "clone_url", *CAPABILITIES}
ACKNOWLEDGEMENTS = {
    "issue_state",
    "issue_link",
    "thread_state",
    "notification_state",
    "visibility",
    "grant",
    "request_access",
    "decision",
    "team",
    "member",
}


def repository(row, args, origin):
    if not (
        isinstance(row, dict)
        and row.keys() == REPO
        and positive(row["id"])
        and slug(row["owner"])
        and slug(row["name"])
        and row["visibility"] in ("public", "private")
        and all(type(row[key]) is bool for key in CAPABILITIES)
        and name(row["clone_url"])
    ):
        return False
    path = f"/git/{row['owner']}/{row['name']}.git"
    if origin.startswith("https://"):
        if row["clone_url"] != origin + path:
            return False
    else:
        match = re.fullmatch(
            r"http://127\.0\.0\.1(?::([1-9][0-9]{0,4}))?" + re.escape(path), row["clone_url"]
        )
        if not match or int(match[1] or 80) > 65535:
            return False
        if not match[1] and origin != "http://127.0.0.1:80":
            return False
    if args.action == "explore" and row["visibility"] != "public":
        return False
    collaborate, push, admin, request = (row[key] for key in CAPABILITIES)
    if row["role"] == "visitor":
        return (
            args.action in ("repo_show", "explore")
            and row["visibility"] == "public"
            and not (collaborate or push or admin)
            and request == (not args.anonymous)
        )
    if args.anonymous or request:
        return False
    match row["role"]:
        case "owner":
            return collaborate and push and admin
        case "writer":
            return collaborate and push and not admin
        case "reader":
            return not push and not admin
    return False


def utc(value):
    return datetime.fromisoformat(value).utcoffset() == timedelta(0)


def authored(row):
    return (
        slug(row["author"])
        and isinstance(row["body"], str)
        and len(row["body"]) <= 16_000
        and utc(row["created_at"])
    )


def pull(row):
    return (
        positive(row["number"])
        and name(row["base"])
        and name(row["head"])
        and row["base"] != row["head"]
        and name(row["title"])
        and bool(row["title"].strip())
        and len(row["title"]) <= 200
        and authored(row)
    )


def tips(row):
    return is_oid(row["base_oid"]) and is_oid(row["head_oid"])


def comment(row):
    return positive(row["id"]) and tips(row) and authored(row) and bool(row["body"].strip())


def preview(data):
    if data["kind"] == "text":
        return isinstance(data["text"], str) and len(data["text"].encode()) <= 512 * 1024
    return data["kind"] in ("binary", "too_large", "unsupported") and data["text"] is None


def text(value, limit, *, blank=False):
    return (
        isinstance(value, str)
        and len(value) <= limit
        and (blank or bool(value.strip()))
        and "\0" not in value
        and not re.search(r"[\ud800-\udfff]", value)
    )


def relative_path(value):
    return (
        name(value)
        and "\0" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def anchor_path(value):
    return relative_path(value) and len(value.encode()) <= 1024


MESSAGE = {"id", "author", "created_at", "body"}
ISSUE = {"number", "title", "author", "created_at", "state", "parent"}
LINKS = {"children", "blocks", "blocked_by", "pulls"}
THREAD = MESSAGE | {
    "base_oid",
    "head_oid",
    "merge_base_oid",
    "path",
    "side",
    "line",
    "excerpt",
    "state",
    "replies",
}
NOTICE = {
    "id",
    "repo_id",
    "owner",
    "repo",
    "kind",
    "number",
    "title",
    "thread_id",
    "actor",
    "created_at",
    "state",
}


def message(row, fields=MESSAGE):
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and positive(row["id"])
        and slug(row["author"])
        and utc(row["created_at"])
        and text(row["body"], 4000)
    )


def messages(rows, check=message):
    return items(rows, check, limit=100) and len({row["id"] for row in rows}) == len(rows)


def issue(row, fields=ISSUE):
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and positive(row["number"])
        and text(row["title"], 200)
        and slug(row["author"])
        and utc(row["created_at"])
        and row["state"] in ("open", "closed")
        and (row["parent"] is None or (positive(row["parent"]) and row["parent"] != row["number"]))
    )


def issue_detail(row, number):
    if not (
        issue(row, ISSUE | LINKS | {"body", "comments"})
        and row["number"] == number
        and text(row["body"], 4000, blank=True)
        and messages(row["comments"])
    ):
        return False
    for key in LINKS:
        links = row[key]
        if not items(links, positive) or links != sorted(set(links)):
            return False
        if key != "pulls" and number in links:
            return False
    return True


def thread(row):
    return (
        message(row, THREAD)
        and tips(row)
        and is_oid(row["merge_base_oid"])
        and anchor_path(row["path"])
        and row["side"] in ("old", "new")
        and positive(row["line"])
        and text(row["excerpt"], 1000, blank=True)
        and "\n" not in row["excerpt"]
        and row["state"] in ("open", "resolved")
        and messages(row["replies"])
    )


def search_results(data, query):
    if not (data.keys() == {"oid", "items"} and is_oid(data["oid"])):
        return False
    rows = data["items"]
    if not isinstance(rows, list) or len(rows) > 200:
        return False
    seen = set()
    size = 0
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"path", "line", "text"}:
            return False
        path, line, source = row["path"], row["line"], row["text"]
        if not (
            relative_path(path)
            and positive(line)
            and name(source)
            and query in source
            and "\n" not in source
            and (path, line) not in seen
        ):
            return False
        seen.add((path, line))
        # Raw grep separates path, line number and text with two NULs and a final LF.
        size += len(path.encode()) + len(str(line)) + len(source.encode()) + 3
    return size <= 512 * 1024


def notice(row):
    return (
        isinstance(row, dict)
        and row.keys() == NOTICE
        and positive(row["id"])
        and positive(row["repo_id"])
        and slug(row["owner"])
        and slug(row["repo"])
        and row["kind"] in ("issue", "issue_comment", "pull", "comment", "thread", "reply")
        and positive(row["number"])
        and text(row["title"], 200)
        and (
            positive(row["thread_id"])
            if row["kind"] in ("thread", "reply")
            else row["thread_id"] is None
        )
        and slug(row["actor"])
        and utc(row["created_at"])
    )


def page(data, before, check):
    if data.keys() != {"items", "next"} or not items(data["items"], check, limit=50):
        return False
    for row in data["items"]:
        if before is not None and row["id"] >= before:
            return False
        before = row["id"]
    cursor = data["next"]
    return cursor is None or (positive(cursor) and bool(data["items"]) and cursor == before)


def ordered(rows, key, check):
    if not items(rows, check):
        return False
    keys = [row[key] for row in rows]
    return keys == sorted(set(keys))


def grant(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"user", "role"}
        and slug(row["user"])
        and row["role"] in ("reader", "writer")
    )


def team(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "role", "members"}
        and slug(row["name"])
        and row["role"] in ("reader", "writer")
        and items(row["members"], slug)
        and row["members"] == sorted(set(row["members"]))
    )


def access_request(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"user", "created_at"}
        and slug(row["user"])
        and utc(row["created_at"])
    )


def access(data, after):
    if data.keys() != {"members", "teams", "requests", "next"}:
        return False
    members = data["members"]
    return (
        ordered(members, "user", grant)
        and (not after or not members or members[0]["user"] > after)
        and (data["next"] is None or (bool(members) and data["next"] == members[-1]["user"]))
        and ordered(data["teams"], "name", team)
        and sum(len(row["members"]) for row in data["teams"]) <= 1000
        and ordered(data["requests"], "user", access_request)
    )


def event(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "actor", "action", "subject", "created_at"}
        and positive(row["id"])
        and (row["actor"] is None or slug(row["actor"]))
        and text(row["action"], 200)
        and text(row["subject"], 200)
        and utc(row["created_at"])
    )


def token_metadata(row):
    if not (
        isinstance(row, dict)
        and row.keys() == {"id", "repo_id", "scope", "issuance_id"}
        and positive(row["id"])
    ):
        return False
    issuance = row["issuance_id"]
    if row["scope"] == "account":
        return row["repo_id"] is None and issuance is None
    return (
        row["scope"] in ("read", "write")
        and positive(row["repo_id"])
        and name(issuance)
        and str(uuid.UUID(issuance)) == issuance
    )


def validate(args, data, origin):
    if not isinstance(data, dict):
        return False
    try:
        if args.action in ACKNOWLEDGEMENTS:
            return data.keys() == {"ok"} and data["ok"] is True
        match args.action:
            case "repos":
                return (
                    data.keys() == {"items"}
                    and items(data["items"], lambda row: repository(row, args, origin))
                    and len({row["id"] for row in data["items"]}) == len(data["items"])
                )
            case "repo":
                return (
                    repository(data, args, origin)
                    and data["name"] == args.name
                    and data["role"] == "owner"
                    and data["visibility"] == "private"
                )
            case "repo_show":
                return repository(data, args, origin) and data["id"] == args.id
            case "explore":
                return page(data, args.before, lambda row: repository(row, args, origin))
            case "access":
                return access(data, args.after)
            case "audit":
                return page(data, args.before, event)
            case "tokens":
                if not page(data, args.before, token_metadata):
                    return False
                ids = [row["issuance_id"] for row in data["items"] if row["issuance_id"]]
                return len(ids) == len(set(ids))
            case "branches":
                return items(data["items"], lambda row: name(row["name"]) and is_oid(row["oid"]))
            case "tree":
                return is_oid(data["oid"]) and items(
                    data["items"],
                    lambda row: (
                        name(row["name"]) and row["kind"] in ("tree", "blob", "unsupported")
                    ),
                )
            case "blob":
                return is_oid(data["oid"]) and preview(data)
            case "pulls":
                return items(data["items"], pull)
            case "pull":
                return pull(data) and all(
                    data[key] == getattr(args, key) for key in ("base", "head", "title", "body")
                )
            case "detail":
                return (
                    pull(data)
                    and data["number"] == args.number
                    and items(data["comments"], comment)
                )
            case "files":
                revision = data["revision"]
                return (
                    tips(revision)
                    and is_oid(revision["merge_base_oid"])
                    and items(data["files"], name, limit=500)
                )
            case "patch":
                return preview(data)
            case "comment":
                return (
                    comment(data)
                    and data["body"] == args.body
                    and data["base_oid"] == args.base_oid
                    and data["head_oid"] == args.head_oid
                )
            case "search":
                return search_results(data, args.query)
            case "issues" | "pull_issues":
                if data.keys() != {"items"} or not items(data["items"], issue):
                    return False
                numbers = [row["number"] for row in data["items"]]
                return numbers == sorted(set(numbers), reverse=True)
            case "issue":
                return (
                    issue(data)
                    and data["title"] == args.title
                    and data["state"] == "open"
                    and data["parent"] is None
                )
            case "issue_detail":
                return issue_detail(data, args.number)
            case "issue_comment" | "reply":
                return message(data) and data["body"] == args.body
            case "threads":
                return (
                    data.keys() == {"items"}
                    and messages(data["items"], thread)
                    and sum(1 + len(row["replies"]) for row in data["items"]) <= 100
                )
            case "thread":
                return (
                    thread(data)
                    and data["state"] == "open"
                    and not data["replies"]
                    and all(
                        data[key] == getattr(args, key)
                        for key in ("path", "side", "line", "base_oid", "head_oid", "body")
                    )
                )
            case "notifications":
                return page(
                    data, args.before, lambda row: notice(row) and row["state"] == args.state
                )
    except (KeyError, TypeError, ValueError):
        return False
    return False


def safe(value, *, multiline=False):
    return "".join(
        c if c.isprintable() or (multiline and c == "\n") else ascii(c)[1:-1] for c in value
    )


def repo_line(row):
    role = row["role"]
    if row["can_administer"]:
        role += " (admin)"
    elif row["can_push"]:
        role += " (can push)"
    elif row["can_collaborate"]:
        role += " (can comment)"
    elif row["can_request_access"]:
        role += " (can request access)"
    else:
        role += " (read-only)"
    return f"{row['id']}  {row['owner']}/{row['name']}  {row['visibility']}  {role}  {row['clone_url']}"


def pull_line(row):
    return (
        f"#{row['number']}  {safe(row['title'])}  "
        f"{safe(row['head'])} -> {safe(row['base'])}  "
        f"by {row['author']}  {safe(row['created_at'])}"
    )


def body_block(body):
    return "\n".join("  " + safe(line) for line in body.split("\n"))


def tip_lines(row):
    return f"base_oid  {row['base_oid']}\nhead_oid  {row['head_oid']}"


def comment_block(row):
    return (
        f"Comment {row['id']} by {row['author']}  {safe(row['created_at'])}\n"
        f"{tip_lines(row)}\n{body_block(row['body'])}"
    )


def issue_line(row):
    parent = f"  parent #{row['parent']}" if row["parent"] is not None else ""
    return (
        f"#{row['number']}  {row['state']}  {safe(row['title'])}  "
        f"by {row['author']}  {safe(row['created_at'])}{parent}"
    )


def message_block(label, row):
    return (
        f"{label} {row['id']} by {row['author']}  {safe(row['created_at'])}\n"
        f"{body_block(row['body'])}"
    )


def issue_block(row):
    lines = [issue_line(row)]
    if row["body"]:
        lines.append(body_block(row["body"]))
    for key, label in (
        ("children", "Children"),
        ("blocks", "Blocks"),
        ("blocked_by", "Blocked by"),
        ("pulls", "Pull requests"),
    ):
        if row[key]:
            lines.append(label + ": " + ", ".join(f"#{number}" for number in row[key]))
    lines.extend(message_block("Comment", comment) for comment in row["comments"])
    return "\n".join(lines)


def thread_block(row):
    lines = [
        f"Thread {row['id']}  {row['state']}  {safe(row['path'])}:{row['line']} ({row['side']})",
        f"  | {safe(row['excerpt'])}",
        tip_lines(row),
        f"merge_base_oid  {row['merge_base_oid']}",
        f"By {row['author']}  {safe(row['created_at'])}",
        body_block(row["body"]),
    ]
    lines.extend(message_block("Reply", reply) for reply in row["replies"])
    return "\n".join(lines)


def notice_line(row):
    target = "Issue" if row["kind"] in ("issue", "issue_comment") else "PR"
    thread = f" thread {row['thread_id']}" if row["thread_id"] else ""
    return (
        f"{row['id']}  {row['state']}  {row['owner']}/{row['repo']} (ID {row['repo_id']})  "
        f"{target} #{row['number']}{thread}  {safe(row['title'])}  "
        f"{row['kind']} by {row['actor']}  {safe(row['created_at'])}"
    )


def access_block(data, repo_id):
    lines = ["Direct grants"]
    lines.extend(f"  {row['user']}  {row['role']}" for row in data["members"])
    if data["next"]:
        lines.append(f"Next page: gp access list {repo_id} --after {data['next']}")
    lines.append("Teams")
    for team in data["teams"]:
        names = ", ".join(team["members"]) or "No members"
        lines.append(f"  {team['name']}  {team['role']}  {names}")
    lines.append("Pending requests")
    lines.extend(f"  {row['user']}  {safe(row['created_at'])}" for row in data["requests"])
    return "\n".join(lines)


def event_line(row):
    actor = row["actor"] or "(operator)"
    return (
        f"{row['id']}  {safe(row['created_at'])}  {actor}  "
        f"{safe(row['action'])}  {safe(row['subject'])}"
    )


def token_line(row):
    if row["scope"] == "account":
        return f"{row['id']}  account"
    return f"{row['id']}  {row['scope']}  repo {row['repo_id']}  issuance_id {row['issuance_id']}"


def page_lines(data, render, command, empty):
    lines = list(map(render, data["items"]))
    if data["next"] is not None:
        lines.append(f"Next page: gp {command} --before {data['next']}")
    return "\n".join(lines) or empty


def human(args, data):
    action = args.action
    if action in ACKNOWLEDGEMENTS:
        return "Request acknowledged."
    match action:
        case "repos":
            return "\n".join(map(repo_line, data["items"])) or "No repositories."
        case "repo" | "repo_show":
            return repo_line(data)
        case "explore":
            command = "--anonymous explore" if args.anonymous else "explore"
            return page_lines(data, repo_line, command, "No public repositories.")
        case "access":
            return access_block(data, args.id)
        case "audit":
            return page_lines(data, event_line, f"access audit {args.id}", "No audit events.")
        case "tokens":
            return page_lines(data, token_line, "auth tokens", "No active tokens.")
        case "branches":
            return (
                "\n".join(f"{row['oid']}  {safe(row['name'])}" for row in data["items"])
                or "No branches."
            )
        case "tree":
            entries = "\n".join(f"{row['kind']}  {safe(row['name'])}" for row in data["items"])
            return f"Commit {data['oid']}\n" + (entries or "Empty tree.")
        case "blob" | "patch":
            header = f"Commit {data['oid']}\n" if action == "blob" else ""
            if data["kind"] == "text":
                return header + safe(data["text"], multiline=True)
            return header + f"No preview ({data['kind']})."
        case "pulls":
            return "\n".join(map(pull_line, data["items"])) or "No pull requests."
        case "pull" | "detail":
            blocks = [pull_line(data)]
            if data["body"]:
                blocks.append(body_block(data["body"]))
            if action == "detail":
                blocks.extend(map(comment_block, data["comments"]))
            return "\n\n".join(blocks)
        case "files":
            revision = data["revision"]
            files = "\n".join(map(safe, data["files"])) or "No changed files."
            return f"{tip_lines(revision)}\nmerge_base_oid  {revision['merge_base_oid']}\n{files}"
        case "comment":
            return comment_block(data)
        case "search":
            hits = "\n".join(
                f"{safe(row['path'])}:{row['line']}: {safe(row['text'])}" for row in data["items"]
            )
            return f"Commit {data['oid']}\n" + (hits or "No matches.")
        case "issues" | "pull_issues":
            return "\n".join(map(issue_line, data["items"])) or "No issues."
        case "issue":
            return issue_line(data)
        case "issue_detail":
            return issue_block(data)
        case "issue_comment":
            return message_block("Comment", data)
        case "reply":
            return message_block("Reply", data)
        case "threads":
            return "\n\n".join(map(thread_block, data["items"])) or "No threads."
        case "thread":
            return thread_block(data)
        case "notifications":
            return page_lines(
                data, notice_line, f"notifications list --state {args.state}", "No notifications."
            )
