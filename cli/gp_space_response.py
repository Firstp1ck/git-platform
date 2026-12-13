"""Wire and input constraints shared by private space commands."""

import re
from uuid import UUID

from gp_response import (
    MAX_FILE_SIZE,
    PULL_STATES,
    branch_name,
    filename,
    items,
    positive,
    preview,
    relative_path,
    sha1,
    slug,
    text,
    timestamp,
    tree_entry,
)

ROLES = ("owner", "manager", "contributor", "reviewer", "viewer")
MODES = ("private", "hybrid", "public")
STATES = (
    "private",
    "unchanged",
    "pending",
    "held",
    "authorized",
    "installed",
    "published",
    "recovery_required",
)


def opaque(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)


def digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def number(value):
    return isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,17}", value)


def boolean(value):
    return type(value) is bool


def label(value):
    return text(value, 80) and value.isprintable()


def project(value):
    return isinstance(value, str) and value.count("/") == 1 and all(map(slug, value.split("/")))


def selection(value):
    return (
        isinstance(value, str)
        and relative_path(value.removesuffix("/"))
        and len(value.encode()) <= 16384
        and value.isprintable()
        and not any(char in value for char in "*?[]\\")
    )


def unique(values, check):
    return items(values, check) and len(values) == len(set(values))


def seals(value):
    if not isinstance(value, str):
        return False
    ids = value.split(",") if value else []
    return unique(ids, opaque) and ids == sorted(ids)


def valid_body(action, body):
    if action in ("close", "reopen", "merge"):
        return body == ""
    return text(body, 16000, blank=action in ("approve", "create"))


RULE = dict(
    branch=branch_name,
    base=branch_name,
    paths=lambda rows: rows and unique(rows, selection),
    pushers=lambda rows: rows and unique(rows, slug),
    additions=boolean,
    deletions=boolean,
)
PROJECT = {
    "mode": dict(mode=lambda value: value in MODES, name=project, seal=seals),
    "scope": dict(
        branches=lambda rows: unique(rows, branch_name), paths=lambda rows: unique(rows, selection)
    ),
    "acknowledge": {},
    "delegate": dict(user=slug, enabled=boolean),
    "create": dict(name=label, base=lambda value: value == "" or branch_name(value)),
}
ACTIONS = {
    **PROJECT,
    "invite": dict(
        user=lambda v: v == "" or slug(v),
        team=lambda v: v == "" or slug(v),
        role=lambda v: v in ROLES[1:],
    ),
    "consent": dict(token_id=number),
    "remove": dict(user=slug),
    "restore": {},
    "publisher": dict(user=slug, base=branch_name, enabled=boolean),
    "copy": dict(file_id=number, destination=opaque),
    "rule": RULE,
    "pause": dict(rule_id=number),
}


def fields(row, checks):
    return (
        isinstance(row, dict)
        and row.keys() == checks.keys()
        and all(check(row[key]) for key, check in checks.items())
    )


def valid_input(kind, space, data):
    if bool(space) == (kind in PROJECT) or not fields(data, ACTIONS[kind]):
        return False
    if kind == "invite":
        return bool(data["user"]) != bool(data["team"])
    if kind == "copy":
        return data["destination"] != space
    return True


def rows(values, check, key, limit=1000, *, descending=False):
    if not items(values, check, limit):
        return False
    keys = [row[key] for row in values]
    return len(keys) == len(set(keys)) and (not descending or keys == sorted(keys, reverse=True))


def member(row):
    return (
        row.keys() == {"user", "role", "source", "team"}
        and slug(row["user"])
        and row["role"] in ROLES
        and row["source"] in ("owner", "direct", "delegation", "team")
        and (slug(row["team"]) if row["source"] == "team" else row["team"] is None)
    )


def token(row):
    return (
        row.keys() == {"id", "scope", "issuance_id", "version"}
        and positive(row["id"])
        and row["scope"] in ("read", "write")
        and isinstance(row["issuance_id"], str)
        and str(UUID(row["issuance_id"])) == row["issuance_id"]
        and positive(row["version"])
    )


SUMMARY = dict(id=opaque, name=label, version=positive, role=lambda v: v in ROLES, sealed=boolean)


def detail(row, args, origin):
    expected = f"{origin}/git/spaces/{args.id}/{args.space}.git"
    return (
        fields(
            row,
            dict(
                **SUMMARY,
                members=lambda values: items(values, member),
                publishers=lambda values: items(
                    values, lambda v: fields(v, dict(user=slug, base=branch_name))
                ),
                rules=lambda values: rows(
                    values,
                    lambda v: fields(v, dict(**RULE, id=positive, active=boolean, publisher=slug)),
                    "id",
                ),
                tokens=lambda values: rows(values, token, "id"),
                clone_url=lambda value: value == expected,
            ),
        )
        and row["id"] == args.space
        and not row["sealed"]
        and any(m["role"] == "owner" for m in row["members"])
        and any(m["user"] == args.identity["user"] for m in row["members"])
        and unique([r["branch"] for r in row["rules"] if r["active"]], branch_name)
    )


def file(row):
    return fields(
        row,
        dict(
            id=positive,
            filename=filename,
            size=lambda v: positive(v) and v <= MAX_FILE_SIZE,
            sha256=digest,
            author=slug,
            created_at=timestamp,
            removed_at=lambda v: v is None or timestamp(v),
        ),
    )


def pull(row):
    return (
        fields(
            row,
            dict(
                number=positive,
                title=lambda v: text(v, 200),
                author=slug,
                base=branch_name,
                head=branch_name,
                state=lambda v: v in PULL_STATES,
                generation=positive,
                created_at=timestamp,
            ),
        )
        and row["base"] != row["head"]
    )


def comment(row):
    return (
        row.keys()
        == {"id", "author", "body", "action", "generation", "base_oid", "head_oid", "created_at"}
        and positive(row["id"])
        and slug(row["author"])
        and positive(row["generation"])
        and row["action"] in ("comment", "approve", "request_changes")
        and valid_body(row["action"], row["body"])
        and sha1(row["base_oid"])
        and sha1(row["head_oid"])
        and timestamp(row["created_at"])
    )


def review(row, number):
    extra = {"body", "base_oid", "head_oid", "files", "patch", "comments"}
    if not (
        extra <= row.keys()
        and pull({key: row[key] for key in row.keys() - extra})
        and row["number"] == number
        and text(row["body"], 16000, blank=True)
        and rows(row["comments"], comment, "id")
        and all(c["generation"] <= row["generation"] for c in row["comments"])
    ):
        return False
    if row["patch"] is None:
        return row["base_oid"] is row["head_oid"] is None and row["files"] == []
    return (
        sha1(row["base_oid"])
        and sha1(row["head_oid"])
        and unique(row["files"], relative_path)
        and text(row["patch"], 8 * 1024 * 1024, blank=True)
    )


def status(row):
    return (
        row.keys()
        == {"sequence", "branch", "oid", "state", "detail", "public_oid", "pull", "created_at"}
        and positive(row["sequence"])
        and branch_name(row["branch"])
        and sha1(row["oid"])
        and row["state"] in STATES
        and text(row["detail"], 65536, blank=True)
        and (row["public_oid"] is None or sha1(row["public_oid"]))
        and (
            positive(row["pull"]) and row["public_oid"] is not None
            if row["state"] == "published"
            else row["pull"] is None
        )
        and timestamp(row["created_at"])
    )


def plan(row, args):
    return (
        row.keys()
        == {
            "plan",
            "sha256",
            "actor",
            "project",
            "action",
            "space",
            "details",
            "readers",
            "expires_at",
        }
        and opaque(row["plan"])
        and digest(row["sha256"])
        and row["actor"] == args.identity["user"]
        and project(row["project"])
        and row["action"] == args.kind
        and row["space"] == args.space
        and row["details"]
        and items(row["details"], lambda v: text(v, 1024 * 1024, blank=True))
        and unique(row["readers"], slug)
        and timestamp(row["expires_at"])
    )


def valid(args, data, origin):
    match args.action:
        case "space_mode":
            return fields(
                data,
                dict(
                    mode=lambda value: value in MODES,
                    version=lambda v: type(v) is int and 0 <= v < 10**18,
                    enabled=boolean,
                    can_create=boolean,
                    acknowledged=boolean,
                    delegates=lambda values: unique(values, slug),
                    branches=lambda values: unique(values, branch_name),
                    paths=lambda values: unique(values, selection),
                ),
            )
        case "space_repository" | "space_upload":
            return fields(data, dict(id=positive))
        case "space_show" | "space_access":
            return detail(data, args, origin)
        case "space_plan":
            return plan(data, args)
        case "space_confirm":
            return (
                data.keys() == {"ok", "space"}
                and data["ok"] is True
                and (data["space"] is None or opaque(data["space"]))
                and (not args.kind or data["space"] == args.space)
            )
        case "space_download":
            return file(data) and data["id"] == args.file_id
        case "space_pr_create":
            return fields(data, dict(number=positive))
        case "space_pr_action" | "space_withdraw" | "space_revoke":
            return data.keys() == {"ok"} and data["ok"] is True
        case "space_pull":
            return review(data, args.number)
        case "space_tree":
            return (
                data.keys() == {"oid", "items"}
                and sha1(data["oid"])
                and rows(data["items"], lambda row: tree_entry(row, strict=True), "name")
            )
        case "space_blob":
            return data.keys() == {"oid", "text", "kind"} and sha1(data["oid"]) and preview(data)
    if data.keys() != {"items"}:
        return False
    values = data["items"]
    match args.action:
        case "space_list":
            return rows(values, lambda row: fields(row, SUMMARY), "id")
        case "space_files":
            return rows(values, file, "id", descending=True)
        case "space_pulls":
            return rows(values, pull, "number", descending=True)
        case "space_branches":
            return rows(values, lambda row: fields(row, dict(name=branch_name, oid=sha1)), "name")
        case "space_status":
            return rows(values, status, "sequence", 50, descending=True)
        case "space_audit":
            return items(
                values,
                lambda row: fields(
                    row,
                    dict(
                        actor=lambda value: value is None or slug(value),
                        action=lambda v: text(v, 200),
                        detail=lambda v: text(v, 65536, blank=True),
                        created_at=timestamp,
                    ),
                ),
                50,
            )
    return False
