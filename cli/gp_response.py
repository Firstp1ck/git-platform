"""Validate complete API responses before rendering any repository data."""

import re
from datetime import datetime, timedelta


def is_oid(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", value)
    )


def positive(value):
    return type(value) is int and value > 0


def name(value):
    return isinstance(value, str) and bool(value)


def slug(value):
    return name(value) and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value))


def items(values, check, limit=1000):
    return isinstance(values, list) and len(values) <= limit and all(map(check, values))


def repository(row):
    return (
        positive(row["id"])
        and slug(row["owner"])
        and slug(row["name"])
        and row["role"] in ("owner", "writer", "reader")
        and name(row["clone_url"])
    )


def authored(row):
    return (
        slug(row["author"])
        and isinstance(row["body"], str)
        and len(row["body"]) <= 16_000
        and datetime.fromisoformat(row["created_at"]).utcoffset() == timedelta(0)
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


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        match args.action:
            case "repos":
                return items(data["items"], repository)
            case "repo":
                return repository(data) and data["name"] == args.name and data["role"] == "owner"
            case "branches":
                return items(data["items"], lambda row: name(row["name"]) and is_oid(row["oid"]))
            case "tree":
                return is_oid(data["oid"]) and items(
                    data["items"],
                    lambda row: name(row["name"])
                    and row["kind"] in ("tree", "blob", "unsupported"),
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
    except (KeyError, TypeError, ValueError):
        return False
    return False


def safe(value, *, multiline=False):
    return "".join(
        c if c.isprintable() or (multiline and c == "\n") else ascii(c)[1:-1] for c in value
    )


def repo_line(row):
    return f"{row['id']}  {row['owner']}/{row['name']}  {row['role']}  " f"{safe(row['clone_url'])}"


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


def human(action, data):
    match action:
        case "repos":
            return "\n".join(map(repo_line, data["items"])) or "No repositories."
        case "repo":
            return repo_line(data)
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
