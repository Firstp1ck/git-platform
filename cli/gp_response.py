"""Validate complete API responses before rendering any repository data."""

import json
import re
import shlex
import socket
import uuid
from datetime import datetime, timedelta


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def dns_host(host):
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    if not all(re.fullmatch(label, part) for part in host.split(".")):
        return False
    # The Linux resolver also treats hexadecimal names like 0x7f.1 as IPv4.
    try:
        socket.inet_aton(host)
    except OSError:
        return not re.fullmatch(r"[0-9.]+", host)
    return False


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
COLUMNS = ("triage", "planned", "active", "done")
REPO = {"id", "owner", "name", "role", "visibility", "clone_url", *CAPABILITIES}
LANDING_WRITES = {
    "decide",
    "check",
    "pull_state",
    "merge",
    "cancel_merge",
    "policy_set",
    "policy_remove",
}
UPLOADS = {"attachment_add", "release_upload", "package_publish"}
DOWNLOADS = {
    "actions_artifact_download",
    "run_download",
    "attachment_download",
    "release_download",
    "package_download",
}
PUBLICATIONS = {"release_publish", "release_upload", "package_publish"}
MAX_FILE_SIZE = 16 * 1024 * 1024
TARGETS = {"issue": ("issue", "issue_comment"), "pull": ("pull", "comment", "thread", "reply")}
PULL_STATES = ("open", "closed", "merged")
ACKNOWLEDGEMENTS = {
    *(LANDING_WRITES - {"merge"}),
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
    "star",
    "unstar",
    "rename",
    "cancel_fork",
    "profile_edit",
    "project_move",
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
            args.action not in ("repos", "repo")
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


def timestamp(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[0-9-]+T[0-9:.]+(?:Z|\+00:00)", value)
        and utc(value)
    )


def authored(row):
    return (
        slug(row["author"])
        and isinstance(row["body"], str)
        and len(row["body"]) <= 16_000
        and utc(row["created_at"])
    )


def pull(row):
    return (
        isinstance(row, dict)
        and positive(row["number"])
        and name(row["base"])
        and name(row["head"])
        and row["base"] != row["head"]
        and ("state" not in row or row["state"] in PULL_STATES)
        and name(row["title"])
        and bool(row["title"].strip())
        and len(row["title"]) <= 200
        and authored(row)
    )


PULL_FIELDS = {"number", "base", "head", "title", "body", "author", "created_at", "state"}
FORK_FLAGS = ("ready", "can_comment", "can_update")


def pull_detail(row, args):
    if "fork" not in row:
        return ":" not in row["head"] and items(row["comments"], comment)
    fork = row["fork"]
    if not (
        row.keys() == PULL_FIELDS | {"comments", "fork"}
        and isinstance(fork, dict)
        and fork.keys() == {"branch", "head_oid", "ref", "generation", "source_id", *FORK_FLAGS}
        and branch_name(row["base"], limit=4096)
        and branch_name(fork["branch"], limit=4096)
        and row["head"] == row["author"] + ":" + fork["branch"]
        and text(row["title"], 200)
        and text(row["body"], 16000, blank=True)
        and timestamp(row["created_at"])
        and sha1(fork["head_oid"])
        and fork["head_oid"] != "0" * 40
        and positive(fork["generation"])
        and all(type(fork[key]) is bool for key in FORK_FLAGS)
        and ordered(row["comments"], "id", fork_comment)
    ):
        return False
    # Reopening advances the lifecycle without resubmitting the commit.
    submitted = re.fullmatch(
        rf"refs/git-platform/proposals/{args.number}/([1-9][0-9]{{0,17}})", fork["ref"]
    )
    if not submitted or int(submitted[1]) > fork["generation"]:
        return False
    identity = getattr(args, "identity", None)
    if fork["can_comment"] and (args.anonymous or identity and identity["scope"] == "read"):
        return False
    if not fork["can_update"]:
        return fork["source_id"] is None
    return (
        fork["ready"]
        and fork["can_comment"]
        and row["state"] == "open"
        and positive(fork["source_id"])
        and fork["source_id"] != args.id
        and (not identity or identity["scope"] == "account" and identity["user"] == row["author"])
    )


def fork_comment(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "author", "body", "base_oid", "head_oid", "created_at"}
        and positive(row["id"])
        and slug(row["author"])
        and sha1(row["base_oid"])
        and sha1(row["head_oid"])
        and text(row["body"], 16_000)
        and timestamp(row["created_at"])
    )


def listed_pull(row):
    if not (pull(row) and row.keys() <= PULL_FIELDS):
        return False
    if ":" not in row["head"]:
        return True
    prefix = row["author"] + ":"
    return row["head"].startswith(prefix) and branch_name(row["head"][len(prefix) :], limit=4096)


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
    return (
        data.keys() == {"oid", "items"}
        and is_oid(data["oid"])
        and search_hits(data["items"], query, "literal")
    )


def search_hits(rows, query, mode):
    if not isinstance(rows, list) or len(rows) > 200:
        return False
    fields = {"path", "line", "text"}
    if mode == "symbol":
        fields.add("definition")
    seen = set()
    size = 0
    for row in rows:
        if not isinstance(row, dict) or row.keys() != fields:
            return False
        path, line, source = row["path"], row["line"], row["text"]
        if not (
            relative_path(path)
            and positive(line)
            and isinstance(source, str)
            and (mode == "regex" or query in source)
            and (mode != "symbol" or type(row["definition"]) is bool)
            and "\n" not in source
            and (path, line) not in seen
        ):
            return False
        seen.add((path, line))
        # Raw grep separates path, line number and text with two NULs and a final LF.
        size += len(path.encode()) + len(str(line)) + len(source.encode()) + 3
    return size <= 512 * 1024


def search_row(row, args, origin):
    if not (
        isinstance(row, dict)
        and row.keys() == {"repo", "ref", "oid", "status", "items"}
        and repository(row["repo"], args, origin)
    ):
        return False
    if row["status"] != "ok":
        return (
            row["status"] in ("empty", "too_large", "unsupported", "unavailable")
            and row["ref"] is None
            and row["oid"] is None
            and row["items"] == []
        )
    return (
        name(row["ref"])
        and len(row["ref"].encode()) <= 4096
        and (args.ref is None or row["ref"] == args.ref)
        and is_oid(row["oid"])
        and search_hits(row["items"], args.query, args.mode)
        and len(json.dumps(row)) <= 1_572_864
    )


def search_page(data, args, origin):
    if data.keys() != {"items", "next"} or not items(
        data["items"], lambda row: search_row(row, args, origin), limit=5
    ):
        return False
    return search_cursor(data, args.repo, args.before)


def search_cursor(data, repo, before):
    ids = []
    for row in data["items"]:
        item = row.get("repo")
        if not isinstance(item, dict) or not positive(item.get("id")):
            return False
        ids.append(item["id"])
    cursor = data["next"]
    if repo is not None:
        return ids == [repo] and cursor is None
    # The scan is newest first. Display order groups originals before forks.
    return (
        len(ids) == len(set(ids))
        and all(before is None or key < before for key in ids)
        and (cursor is None or (positive(cursor) and bool(ids) and cursor == min(ids)))
    )


def notice(row, fields=NOTICE):
    return (
        isinstance(row, dict)
        and row.keys() == fields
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


def token_metadata(row, *, package=False):
    if not (
        isinstance(row, dict)
        and row.keys() == {"id", "repo_id", "scope", "issuance_id"}
        and positive(row["id"])
    ):
        return False
    issuance = row["issuance_id"]
    if not package and row["scope"] == "account":
        return row["repo_id"] is None and issuance is None
    return (
        row["scope"] in (("download", "publish") if package else ("read", "write"))
        and positive(row["repo_id"])
        and name(issuance)
        and str(uuid.UUID(issuance)) == issuance
    )


def social(data, args, origin):
    flags = {"starred", "can_star", "can_fork"}
    if not (
        data.keys() == {"stars", "source", *flags}
        and type(data["stars"]) is int
        and data["stars"] >= 0
        and all(type(data[key]) is bool for key in flags)
        and (not args.anonymous or not any(data[key] for key in flags))
        and (not data["starred"] or data["stars"] > 0)
        and (not data["can_fork"] or data["can_star"])
    ):
        return False
    source = data["source"]
    return source is None or (repository(source, args, origin) and source["id"] != args.id)


def stargazer(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "user"}
        and positive(row["id"])
        and slug(row["user"])
    )


def pending_fork(row, args, origin):
    if not (
        isinstance(row, dict)
        and row.keys() == {"id", "name", "request_id", "source"}
        and positive(row["id"])
        and slug(row["name"])
        and name(row["request_id"])
        and str(uuid.UUID(row["request_id"])) == row["request_id"]
    ):
        return False
    source = row["source"]
    return source is None or (
        repository(source, args, origin)
        and source["visibility"] == "public"
        and source["id"] != row["id"]
    )


def profile(data, user):
    return (
        data.keys() == {"user", "bio", "repositories", "contributions"}
        and data["user"] == user
        and text(data["bio"], 500, blank=True)
        and all(
            type(data[key]) is int and data[key] >= 0 for key in ("repositories", "contributions")
        )
    )


def project(row, fields):
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and positive(row["id"])
        and text(row["name"], 80)
    )


def card(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"kind", "number", "title", "state", "column"}
        and row["kind"] in ("issue", "pull")
        and positive(row["number"])
        and text(row["title"], 200)
        and row["state"] in (PULL_STATES if row["kind"] == "pull" else ("open", "closed"))
        and row["column"] in COLUMNS
    )


def board(data, project_id):
    if not (
        project(data, {"id", "name", "items"})
        and data["id"] == project_id
        and items(data["items"], card)
    ):
        return False
    keys = [(COLUMNS.index(row["column"]), row["kind"], row["number"]) for row in data["items"]]
    return keys == sorted(keys) and len({key[1:] for key in keys}) == len(keys)


def sha1(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}", value))


def branch_name(value, limit=255):
    return (
        name(value)
        and len(value.encode()) <= limit
        and not re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{", value)
        and not value.endswith(".")
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def check_name(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value))


def policy(row, *, summary=False):
    return (
        isinstance(row, dict)
        and row.keys() == {"branch", "version", "protected", "approvals", "checks", "queue_only"}
        and branch_name(row["branch"], 4096 if summary and not row["protected"] else 255)
        and type(row["version"]) is int
        and 0 <= row["version"] < 10**18
        and type(row["protected"]) is bool
        and type(row["queue_only"]) is bool
        and type(row["approvals"]) is int
        and 0 <= row["approvals"] <= 10
        and items(row["checks"], check_name, limit=16)
        and row["checks"] == sorted(set(row["checks"]))
        and (row["protected"] or not (row["approvals"] or row["checks"] or row["queue_only"]))
    )


REVIEW_ENTRY = {"id", "actor", "generation", "base_oid", "head_oid", "created_at"}
BLOCKERS = (
    "recovery_required",
    "merged",
    "closed",
    "comparison_unavailable",
    "empty_change",
    "active_attempt",
    "changes_requested",
    "approvals_missing",
    "checks_required",
    "queue_only",
    "queue_waiting",
)
ATTEMPT_STATES = (
    "waiting",
    "publishing",
    "merged",
    "cancelled",
    "stale",
    "blocked",
    "conflict",
    "failed",
    "recovery_required",
)


def review_entry(row, fields):
    return (
        isinstance(row, dict)
        and row.keys() == REVIEW_ENTRY | fields
        and positive(row["id"])
        and slug(row["actor"])
        and utc(row["created_at"])
        and positive(row["generation"])
        and sha1(row["base_oid"])
        and sha1(row["head_oid"])
    )


def decision(row, *, summary=False):
    if summary:
        return review_entry(row, {"decision"}) and row["decision"] in ("approve", "request_changes")
    return (
        review_entry(row, {"decision", "body"})
        and row["decision"] in ("approve", "request_changes", "withdraw")
        and text(row["body"], 4000, blank=row["decision"] != "request_changes")
    )


def check(row):
    return (
        review_entry(row, {"producer", "name", "status"})
        and row["producer"] == "manual"
        and check_name(row["name"])
        and row["status"] in ("pending", "success", "failure", "cancelled")
    )


def attempt(row, *, listing=False):
    fields = {"number", "method", "queued", "status", "reason"}
    if not listing:
        fields.add("result")
    if not (
        review_entry(row, fields)
        and positive(row["number"])
        and row["method"] in ("merge", "squash")
        and type(row["queued"]) is bool
        and row["status"] in ATTEMPT_STATES
        and (row["reason"] is None or text(row["reason"], 200))
    ):
        return False
    if listing:
        return True
    result = row["result"]
    if row["status"] != "merged":
        return result is None
    parents = [row["base_oid"]]
    if row["method"] == "merge":
        parents.append(row["head_oid"])
    return (
        isinstance(result, dict)
        and result.keys() == {"oid", "tree", "parents", "verified", "reachable"}
        and sha1(result["oid"])
        and sha1(result["tree"])
        and result["parents"] == parents
        and type(result["verified"]) is bool
        and (
            result["reachable"] is None
            or (result["verified"] and type(result["reachable"]) is bool)
        )
    )


def review(data, args):
    flags = ("can_decide", "can_report", "can_manage")
    if not (
        data.keys()
        == {
            "state",
            "generation",
            "revision",
            "policy",
            "decisions",
            "checks",
            "blockers",
            "attempt",
            *flags,
        }
        and data["state"] in PULL_STATES
        and positive(data["generation"])
        and policy(data["policy"], summary=True)
        and all(type(data[key]) is bool and not (args.anonymous and data[key]) for key in flags)
        and items(data["blockers"], lambda key: key in BLOCKERS, limit=len(BLOCKERS))
        and data["blockers"] == [key for key in BLOCKERS if key in data["blockers"]]
        and ordered(data["decisions"], "actor", lambda row: decision(row, summary=True))
        and ordered(data["checks"], "name", check)
        and len(data["checks"]) <= 100
        and (
            data["attempt"] is None
            or (attempt(data["attempt"]) and data["attempt"]["number"] == args.number)
        )
    ):
        return False
    if data["state"] != "open":
        if data["blockers"] not in ([data["state"]], ["recovery_required", data["state"]]):
            return False
    elif "closed" in data["blockers"] or "merged" in data["blockers"]:
        return False
    revision = data["revision"]
    if revision is None:
        return (
            not data["decisions"]
            and not data["checks"]
            and (data["state"] != "open" or "comparison_unavailable" in data["blockers"])
        )
    return (
        isinstance(revision, dict)
        and revision.keys() == {"base_oid", "head_oid", "merge_base_oid"}
        and all(map(sha1, revision.values()))
        and all(
            row["generation"] == data["generation"]
            and row["base_oid"] == revision["base_oid"]
            and row["head_oid"] == revision["head_oid"]
            for row in data["decisions"] + data["checks"]
        )
    )


def filename(value):
    return (
        name(value)
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,119}", value))
        and not value.endswith((" ", "."))
    )


def package_part(value):
    return name(value) and bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value))


def tag(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "oid", "kind", "target_kind", "commit", "release_id"}
        and branch_name(row["name"], 1024)
        and sha1(row["oid"])
        and row["target_kind"] in ("commit", "tree", "blob")
        and row["kind"] in ("tag", row["target_kind"])
        and (
            sha1(row["commit"]) and (row["kind"] == "tag" or row["commit"] == row["oid"])
            if row["target_kind"] == "commit"
            else row["commit"] is None and row["release_id"] is None
        )
        and (row["release_id"] is None or positive(row["release_id"]))
    )


def attributed(row):
    return positive(row["id"]) and slug(row["author"]) and utc(row["created_at"])


def tree_entry(row, *, strict):
    if not isinstance(row, dict) or row["kind"] not in ("tree", "blob", "unsupported"):
        return False
    if not strict:
        return name(row["name"])
    return (
        row.keys() == {"name", "kind"}
        and relative_path(row["name"])
        and "/" not in row["name"]
        and not re.search(r"[\ud800-\udfff]", row["name"])
    )


def file_metadata(row, discussion=None):
    fields = {"id", "filename", "size", "sha256", "media", "author", "created_at", "removed_at"}
    if discussion:
        fields.update(("target", "target_id"))
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and attributed(row)
        and filename(row["filename"])
        and positive(row["size"])
        and row["size"] <= MAX_FILE_SIZE
        and name(row["sha256"])
        and bool(re.fullmatch(r"[0-9a-f]{64}", row["sha256"]))
        and row["media"] in ("png", "jpeg", "webm", "mp4", "other")
        and (row["removed_at"] is None or utc(row["removed_at"]))
        and (
            not discussion
            or (
                row["target"] in TARGETS[discussion.kind]
                and positive(row["target_id"])
                and (row["target"] != discussion.kind or row["target_id"] == discussion.number)
            )
        )
    )


def publication(row, *, package=False, detail=False):
    fields = {"id", "author", "created_at", "source"}
    fields.update(("name", "version", "file") if package else ("title",))
    if detail:
        fields.add("source_state")
        if not package:
            fields.add("notes")
    if not isinstance(row, dict) or row.keys() != fields or not attributed(row):
        return False
    source = row["source"]
    if not (
        isinstance(source, dict)
        and source.keys() == {"kind", "name", "oid", "commit"}
        and source["kind"] in ("branch", "tag")
        and branch_name(source["name"], 1024)
        and sha1(source["oid"])
        and sha1(source["commit"])
        and (source["kind"] == "tag" or source["oid"] == source["commit"])
        and (not detail or row["source_state"] in ("current", "missing", "moved"))
    ):
        return False
    if package:
        return (
            package_part(row["name"])
            and package_part(row["version"])
            and file_metadata(row["file"])
            and row["author"] == row["file"]["author"]
        )
    return (
        source["kind"] == "tag"
        and text(row["title"], 200)
        and (not detail or text(row["notes"], 16_000, blank=True))
    )


def validate(args, data, origin):
    if not isinstance(data, dict):
        return False
    try:
        if args.action in ACKNOWLEDGEMENTS:
            return data.keys() == {"ok"} and data["ok"] is True
        if args.action in UPLOADS or args.action == "release_publish":
            return data.keys() == {"id"} and positive(data["id"])
        match args.action:
            case "tags":
                return data.keys() == {"items"} and ordered(data["items"], "name", tag)
            case "tag":
                return tag(data) and data["name"] == args.name
            case "attachments":
                return page(data, args.before, lambda row: file_metadata(row, args))
            case "attachment_download":
                return file_metadata(data, args) and data["id"] == args.file_id
            case "assets":
                return page(data, args.before, file_metadata)
            case "release_download":
                return file_metadata(data) and data["id"] == args.file_id
            case "releases" | "packages":
                return page(
                    data,
                    args.before,
                    lambda row: publication(row, package=args.action == "packages"),
                )
            case "release":
                return publication(data, detail=True) and data["id"] == args.release
            case "package" | "package_download" | "package_resolve":
                if not publication(data, package=True, detail=True):
                    return False
                if args.action == "package_resolve":
                    return data["name"] == args.name and data["version"] == args.version
                return data["id"] == args.package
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
            case "resolve":
                return repository(data, args, origin) and data["owner"] == args.slug.split("/")[0]
            case "explore" | "starred" | "profile_repos":
                return page(
                    data,
                    args.before,
                    lambda row: (
                        repository(row, args, origin)
                        and (args.action != "profile_repos" or row["owner"] == args.user)
                    ),
                )
            case "social":
                return social(data, args, origin)
            case "stargazers":
                return page(data, args.before, stargazer) and len(
                    {row["user"] for row in data["items"]}
                ) == len(data["items"])
            case "pending_forks":
                return page(data, args.before, lambda row: pending_fork(row, args, origin)) and all(
                    len({row[key] for row in data["items"]}) == len(data["items"])
                    for key in ("request_id", "name")
                )
            case "fork" | "project_create" | "merge":
                return (
                    data.keys() == {"id"}
                    and positive(data["id"])
                    and (args.action != "fork" or data["id"] != args.id)
                )
            case "profile":
                return profile(data, args.user)
            case "activity" | "profile_activity":
                return page(
                    data,
                    args.before,
                    lambda row: (
                        notice(row, NOTICE - {"state"})
                        and (args.action != "profile_activity" or row["actor"] == args.user)
                    ),
                )
            case "projects":
                return (
                    data.keys() == {"items"}
                    and len(data["items"]) <= 100
                    and ordered(data["items"], "id", lambda row: project(row, {"id", "name"}))
                    and len({row["name"] for row in data["items"]}) == len(data["items"])
                )
            case "project_show":
                return board(data, args.project)
            case "policies":
                return (
                    data.keys() == {"items"}
                    and len(data["items"]) <= 32
                    and ordered(
                        data["items"], "branch", lambda row: policy(row) and row["protected"]
                    )
                )
            case "policy":
                return policy(data) and data["branch"] == args.branch
            case "review":
                return review(data, args)
            case "reviews":
                return page(data, args.before, decision)
            case "checks":
                return page(data, args.before, check)
            case "merges":
                return page(data, args.before, lambda row: attempt(row, listing=True))
            case "attempt":
                return attempt(data) and data["id"] == args.attempt
            case "code_search":
                return search_page(data, args, origin)
            case "access":
                return access(data, args.after)
            case "audit":
                return page(data, args.before, event)
            case "tokens" | "package_tokens":
                if not page(
                    data,
                    args.before,
                    lambda row: token_metadata(row, package=args.action == "package_tokens"),
                ):
                    return False
                ids = [row["issuance_id"] for row in data["items"] if row["issuance_id"]]
                return len(ids) == len(set(ids))
            case "branches":
                return items(data["items"], lambda row: name(row["name"]) and is_oid(row["oid"]))
            case "tree" | "tag_tree":
                strict = args.action == "tag_tree"
                if strict and (data.keys() != {"oid", "items"} or not sha1(data["oid"])):
                    return False
                return is_oid(data["oid"]) and items(
                    data["items"], lambda row: tree_entry(row, strict=strict)
                )
            case "blob" | "tag_blob":
                if args.action == "tag_blob" and (
                    data.keys() != {"oid", "text", "kind"} or not sha1(data["oid"])
                ):
                    return False
                return is_oid(data["oid"]) and preview(data)
            case "pulls":
                return items(data["items"], listed_pull)
            case "pull":
                return (
                    pull(data)
                    and data.get("state", "open") == "open"
                    and all(
                        data[key] == getattr(args, key) for key in ("base", "head", "title", "body")
                    )
                )
            case "detail":
                return pull(data) and data["number"] == args.number and pull_detail(data, args)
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


def shell_argument(value):
    if value.isprintable():
        return shlex.quote(value)
    # Bash byte escapes preserve invisible ref characters across copy and paste.
    return "$'" + "".join(f"\\x{byte:02x}" for byte in value.encode()) + "'"


def command(args, action):
    account = f" --account {args.account}" if args.account else ""
    guest = " --anonymous" if args.anonymous else ""
    return f"gp{account}{guest} {action}"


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
        f"by {row['author']}  {safe(row['created_at'])}  state {row.get('state', 'unknown')}"
    )


def fork_block(args, row):
    fork = row["fork"]
    number = row["number"]
    lines = [
        f"Fork revision  {fork['head_oid']}  generation {fork['generation']}",
        f"Published ref  {fork['ref']}",
        "  ".join(f"{key} {'yes' if fork[key] else 'no'}" for key in FORK_FLAGS),
        "Workflows cannot run on fork pull requests. Required runner checks block merging.",
    ]
    if fork["ready"]:
        lines.append(
            "Ready for checkout  " + command(args, f"pr checkout {args.id} {number} DIRECTORY")
        )
        if fork["can_comment"]:
            lines.append("Use pr comment, pr thread or pr reply to participate in this review.")
    else:
        lines.append(
            "Import pending. Check again with " + command(args, f"pr show {args.id} {number}")
        )
    if fork["can_update"]:
        lines.append(
            command(
                args,
                f"pr preview-fork {args.id} --number {number} --source {fork['source_id']} "
                f"--base={shell_argument(row['base'])} --head={shell_argument(fork['branch'])}",
            )
        )
    return "\n".join(lines)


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
    state = f"{row['state']}  " if "state" in row else ""
    return (
        f"{row['id']}  {state}{row['owner']}/{row['repo']} (ID {row['repo_id']})  "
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


def social_block(data):
    state = "starred" if data["starred"] else "not starred"
    lines = [
        f"Stars: {data['stars']}  {state}",
        f"Can star: {'yes' if data['can_star'] else 'no'}  Can fork: {'yes' if data['can_fork'] else 'no'}",
    ]
    if data["source"]:
        lines.append("Source: " + repo_line(data["source"]))
        lines.append(f"git remote add upstream {data['source']['clone_url']}")
    return "\n".join(lines)


def pending_line(row):
    target, name, key = row["id"], row["name"], row["request_id"]
    lines = [f"{target}  {name}  request_id {key}"]
    if source := row["source"]:
        lines.append("  Source: " + repo_line(source))
        lines.append(f"  Retry: gp repo fork {source['id']} {name} --request-id {key}")
    lines.append(f"  Cancel: gp repo cancel-fork {target} --confirm {name}")
    return "\n".join(lines)


def project_line(row):
    return f"{row['id']}  {safe(row['name'])}"


def board_block(data, legacy):
    lines = [project_line(data)]
    for row in data["items"]:
        target = "Issue" if row["kind"] == "issue" else "PR"
        state = "unknown" if legacy and row["kind"] == "pull" else row["state"]
        lines.append(f"  {row['column']}  {target} #{row['number']}  {state}  {safe(row['title'])}")
    return "\n".join(lines) if data["items"] else lines[0] + "\nNo cards."


def display_hits(row, definitions):
    if definitions:
        return [hit for hit in row["items"] if hit["definition"]]
    return row["items"]


def search_block(args, data):
    lines = []
    for row in data["items"]:
        lines.append(repo_line(row["repo"]))
        if row["status"] != "ok":
            lines.append(
                "  Empty repository."
                if row["status"] == "empty"
                else f"  Scan failed: {row['status']}"
            )
            continue
        hits = display_hits(row, args.definitions)
        if args.definitions and row["items"]:
            unit = "likely definition" if len(hits) == 1 else "likely definitions"
        else:
            unit = "match" if len(hits) == 1 else "matches"
        lines.append(f"  {safe(row['ref'])}  {row['oid']}  {len(hits)} {unit}")
        for hit in hits:
            label = ""
            if args.mode == "symbol":
                label = "likely definition  " if hit["definition"] else "reference  "
            lines.append(f"  {label}{safe(hit['path'])}:{hit['line']}: {safe(hit['text'])}")
    if data["next"] is not None:
        lines.append(f"Next page: repeat the same search with --before {data['next']}")
    return "\n".join(lines) or "No repositories scanned."


def policy_line(row):
    branch = f"{safe(row['branch'])}  version {row['version']}"
    if not row["protected"]:
        return f"{branch}  unprotected"
    queue = "queue only" if row["queue_only"] else "direct or queued"
    checks = ", ".join(row["checks"]) or "none"
    return f"{branch}  protected  approvals {row['approvals']}  required manual checks {checks}  {queue}"


def report_line(row):
    label = row["decision"] if "decision" in row else f"manual {row['name']}  {row['status']}"
    return f"{row['id']}  {label}  by {row['actor']}  {safe(row['created_at'])}"


def history_block(row):
    block = f"{report_line(row)}  generation {row['generation']}\n{tip_lines(row)}"
    if row.get("body"):
        block += "\n" + body_block(row["body"])
    return block


def attempt_block(args, row):
    route = "queued" if row["queued"] else "direct"
    lines = [
        f"Attempt {row['id']}  PR #{row['number']}  {route} {row['method']}  "
        f"by {row['actor']}  {safe(row['created_at'])}",
        f"Recorded status {row['status']}  generation {row['generation']}",
        tip_lines(row),
    ]
    if row["reason"]:
        lines.append(safe(row["reason"]))
    if row["status"] == "recovery_required":
        lines.append("Contact the operator before another submission.")
    elif row["status"] == "waiting" and row["queued"]:
        lines.append(
            "An operator must run the queue while the submitter's original access is valid."
        )
    if "result" not in row:
        prefix = "--anonymous " if args.anonymous else ""
        lines.append(f"Check evidence with gp {prefix}merge show {args.id} {row['id']}")
    elif result := row["result"]:
        evidence = "verified" if result["verified"] else "unverified"
        reachable = {None: "unknown", True: "yes", False: "no"}[result["reachable"]]
        lines.extend(
            [
                f"Historical merge evidence {evidence}",
                f"Result commit  {result['oid']}",
                f"Tree  {result['tree']}",
                "Parents  " + " ".join(result["parents"]),
                f"Reachable from current target  {reachable}",
            ]
        )
    return "\n".join(lines)


def review_block(args, data):
    blockers = ", ".join(data["blockers"]) or "none reported"
    lines = [
        f"PR #{args.number}  state {data['state']}  generation {data['generation']}",
        f"Blockers  {blockers}",
    ]
    if "recovery_required" in data["blockers"]:
        lines.append("Contact the operator before another submission.")
    if "checks_required" in data["blockers"]:
        lines.append("Required checks have not passed.")
        if not args.anonymous:
            lines.append(
                f"Members can inspect runner checks with gp pr runner-checks {args.id} {args.number}."
            )
    if revision := data["revision"]:
        lines.extend([tip_lines(revision), f"merge_base_oid  {revision['merge_base_oid']}"])
    else:
        lines.append("Current comparison unavailable.")
    lines.append(policy_line(data["policy"]))
    lines.append(
        "  ".join(
            f"{flag} {'yes' if data[flag] else 'no'}"
            for flag in ("can_decide", "can_report", "can_manage")
        )
    )
    lines.extend(report_line(row) for row in data["decisions"])
    reports = {row["name"]: row for row in data["checks"]}
    for name in data["policy"]["checks"]:
        row = reports.pop(name, None)
        lines.append("Required  " + (report_line(row) if row else f"{name}  missing"))
    lines.extend("Optional  " + report_line(row) for row in reports.values())
    if data["attempt"]:
        lines.append(attempt_block(args, data["attempt"]))
    return "\n".join(lines)


def tag_line(row):
    fields = [safe(row["name"]), f"{row['kind']} {row['oid']}"]
    if row["commit"]:
        fields.append(f"commit {row['commit']}" if row["kind"] == "tag" else "lightweight")
    else:
        fields.append(f"{row['target_kind']} target, no commit source")
    if row["release_id"]:
        fields.append(f"release {row['release_id']}")
    return "  ".join(fields)


def file_line(row):
    target = f"{row['target']} {row['target_id']}  " if "target" in row else ""
    removed = ""
    if row["removed_at"]:
        removed = f"  Withdrawn {safe(row['removed_at'])}. Metadata and previous downloads remain."
    return (
        f"{target}file {row['id']}  {row['filename']}  {row['size']} bytes  {row['media']}  "
        f"by {row['author']}  {safe(row['created_at'])}{removed}\n  SHA-256 {row['sha256']}"
    )


def publication_block(row):
    title = f"{row['name']} {row['version']}" if "file" in row else safe(row["title"])
    source = row["source"]
    lines = [
        f"{row['id']}  {title}  by {row['author']}  {safe(row['created_at'])}",
        f"  {source['kind']} {safe(source['name'])}  {source['oid']}",
        f"  Recorded commit {source['commit']} (publisher supplied)",
    ]
    if "source_state" in row:
        state = row["source_state"]
        lines.append(
            "  Source current."
            if state == "current"
            else f"  Warning: source {state}. Check the recorded commit before use."
        )
    if "file" in row:
        lines.append("  " + file_line(row["file"]))
    if row.get("notes"):
        lines.append(body_block(row["notes"]))
    return "\n".join(lines)


def human(args, data):
    action = args.action
    if action in ACKNOWLEDGEMENTS:
        return "Request acknowledged."
    if action in DOWNLOADS:
        return f"Verified and saved to {safe(args.output)}\n{file_line(data)}"
    match action:
        case "tags":
            return "\n".join(map(tag_line, data["items"])) or "No tags."
        case "tag":
            return tag_line(data)
        case "attachments":
            return page_lines(
                data,
                file_line,
                f"attachment list {args.id} {args.kind} {args.number}",
                "No attachments.",
            )
        case "assets":
            prefix = "--anonymous " if args.anonymous else ""
            return page_lines(
                data, file_line, f"{prefix}release assets {args.id} {args.release}", "No assets."
            )
        case "releases" | "packages":
            prefix = "--anonymous " if args.anonymous else ""
            return page_lines(
                data, publication_block, f"{prefix}{action[:-1]} list {args.id}", f"No {action}."
            )
        case "release" | "package" | "package_resolve":
            return publication_block(data)
        case "attachment_add" | "release_upload":
            return f"File ID: {data['id']}"
        case "release_publish":
            return f"Release ID: {data['id']}"
        case "package_publish":
            return f"Package ID: {data['id']}"
        case "package_tokens":
            return page_lines(data, token_line, "auth package-tokens", "No active package tokens.")
        case "repos":
            return "\n".join(map(repo_line, data["items"])) or "No repositories."
        case "repo" | "repo_show" | "resolve":
            return repo_line(data)
        case "explore":
            command = "--anonymous explore" if args.anonymous else "explore"
            if args.query is not None:
                command += f" --query={shlex.quote(args.query)}"
            if args.kind is not None:
                command += f" --kind {args.kind}"
            return page_lines(data, repo_line, command, "No public repositories.")
        case "starred":
            return page_lines(data, repo_line, "starred", "No starred repositories.")
        case "social":
            return social_block(data)
        case "stargazers":
            return page_lines(
                data,
                lambda row: f"{row['id']}  {row['user']}",
                f"repo stargazers {args.id}",
                "No stargazers.",
            )
        case "fork":
            return f"Fork acknowledged. Repository ID: {data['id']}"
        case "pending_forks":
            return page_lines(data, pending_line, "repo pending-forks", "No pending forks.")
        case "profile":
            return (
                f"{data['user']}  Repositories: {data['repositories']}  Contributions: {data['contributions']}\n"
                + (body_block(data["bio"]) if data["bio"] else "No biography.")
            )
        case "profile_repos" | "profile_activity":
            prefix = "--anonymous " if args.anonymous else ""
            if action == "profile_repos":
                return page_lines(
                    data, repo_line, f"{prefix}profile repos {args.user}", "No repositories."
                )
            return page_lines(
                data, notice_line, f"{prefix}profile activity {args.user}", "No contributions."
            )
        case "activity":
            return page_lines(data, notice_line, "activity", "No activity.")
        case "projects":
            return "\n".join(map(project_line, data["items"])) or "No projects."
        case "project_create":
            return f"Project ID: {data['id']}"
        case "project_show":
            return board_block(data, args.legacy_board)
        case "policies":
            return "\n".join(map(policy_line, data["items"])) or "No protected branches."
        case "policy":
            return policy_line(data)
        case "review":
            return review_block(args, data)
        case "reviews" | "checks" | "merges":
            prefix = "--anonymous " if args.anonymous else ""
            if action == "merges":
                return page_lines(
                    data,
                    lambda row: attempt_block(args, row),
                    f"{prefix}merge list {args.id}",
                    "No attempts.",
                )
            return page_lines(
                data, history_block, f"{prefix}pr {action} {args.id} {args.number}", f"No {action}."
            )
        case "attempt":
            return attempt_block(args, data)
        case "merge":
            return (
                f"Attempt {data['id']} accepted. Verify with gp merge show {args.id} {data['id']}."
            )
        case "code_search":
            return search_block(args, data)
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
        case "tree" | "tag_tree":
            entries = "\n".join(f"{row['kind']}  {safe(row['name'])}" for row in data["items"])
            return f"Commit {data['oid']}\n" + (entries or "Empty tree.")
        case "blob" | "tag_blob" | "patch":
            header = f"Commit {data['oid']}\n" if action != "patch" else ""
            if data["kind"] == "text":
                return header + safe(data["text"], multiline=True)
            return header + f"No preview ({data['kind']})."
        case "pulls":
            return "\n".join(map(pull_line, data["items"])) or "No pull requests."
        case "pull" | "detail":
            blocks = [pull_line(data)]
            if action == "detail" and "fork" in data:
                blocks.append(fork_block(args, data))
            if action == "pull":
                blocks.append(
                    f"PR creation snapshot. Check current state with gp pr show {args.id} {data['number']}."
                )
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
