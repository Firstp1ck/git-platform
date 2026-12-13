"""Repository discussions and explicit publication of direct fork revisions."""

import json
import re
import sys
from argparse import Namespace
from urllib.parse import urlencode

import gp_response
from gp_http import Failure
from gp_response import (
    body_block,
    command,
    items,
    ordered,
    positive,
    relative_path,
    safe,
    sha1,
    shell_argument,
    slug,
    text,
    timestamp,
)
from gp_transfer import UsageError

CATEGORIES = ("general", "ideas", "qna")
READS = {
    "/community-inbox": "community_inbox",
    "/repos/{id}/community": "community_show",
    "/repos/{id}/discussions": "discussion_list",
    "/repos/{id}/discussions/{number}": "discussion_show",
    "/repos/{id}/fork-sources": "fork_sources",
    "/repos/{id}/fork-preview": "fork_preview",
    "/repos/{id}/pulls/{number}": "detail",
}
EVENTS = ("discussion", "discussion_reply", "answer", "fork_pull", "fork_update", "fork_comment")
COMMUNITY_FLAGS = ("can_administer", "can_post", "can_propose")
TOPIC_FLAGS = ("can_reply", "can_answer", "can_moderate")
SUMMARY = {
    "number",
    "category",
    "title",
    "author",
    "created_at",
    "state",
    "version",
    "hidden",
    "replies",
    "answer_id",
}
DETAIL = SUMMARY | {"body", "messages", *TOPIC_FLAGS}
DISCLOSURE = (
    "Publication can make the author, head branch name, full commit, commit metadata and "
    "all reachable history public, including deleted files and merged ancestors. "
    "The changed files do not limit disclosure. History can remain available after closure, "
    "squash, updates or further private fork pushes."
)


def filters(args):
    return {key: getattr(args, key) for key in ("category", "state", "q") if getattr(args, key)}


def endpoint(args):
    action = args.action
    if action == "community_inbox":
        return "/api/v1/community-inbox" + (f"?before={args.before}" if args.before else ""), None
    repo = f"/api/v1/repos/{args.id}"
    if action == "community_show":
        return repo + "/community", None
    if action == "community_set":
        return repo + "/community", dict(outside=args.outside, version=args.version)
    if action.startswith("fork_"):
        return proposal_endpoint(args, repo)
    topics = repo + "/discussions"
    if action == "discussion_list":
        params = filters(args)
        if args.before:
            params["before"] = args.before
        return topics + ("?" + urlencode(params) if params else ""), None
    if action == "discussion_create":
        return topics, dict(
            category=args.category,
            title=args.title,
            body=args.body,
            visibility_version=args.visibility_version,
        )
    topic = f"{topics}/{args.number}"
    if action == "discussion_show":
        return topic, None
    if action == "discussion_reply":
        return topic + "/replies", dict(body=args.body, visibility_version=args.visibility_version)
    if action in ("discussion_answer", "discussion_unanswer"):
        return topic + "/answer", dict(
            version=args.version, reply_id=str(args.reply) if action == "discussion_answer" else ""
        )
    if action in ("discussion_close", "discussion_reopen"):
        return topic + "/state", dict(
            version=args.version, state="closed" if action == "discussion_close" else "open"
        )
    return topic + "/moderate", dict(
        version=args.version,
        reply_id=str(args.reply or ""),
        hidden="true" if action == "discussion_hide" else "false",
    )


def proposal_endpoint(args, repo):
    if args.action == "fork_sources":
        return repo + "/fork-sources", None
    if args.source == args.id:
        raise UsageError("Choose a direct fork from pr sources.")
    fields = dict(source_id=str(args.source), base=args.base, head=args.head)
    if args.action == "fork_preview":
        if args.number:
            fields["number"] = str(args.number)
        return repo + "/fork-preview?" + urlencode(fields), None
    if args.base_oid == args.head_oid or "0" * 40 in (args.base_oid, args.head_oid):
        raise UsageError("Use distinct commit IDs from pr preview-fork.")
    fields.update(
        base_oid=args.base_oid,
        head_oid=args.head_oid,
        visibility_version=args.visibility_version,
        upstream_name=args.upstream_name,
        source_visibility_version=args.source_visibility_version,
        generation=str(args.generation),
        confirm="publish-history",
    )
    if args.action == "fork_create":
        if len(args.body) > 16_000:
            raise UsageError("Use at most 16,000 characters for the pull request body.")
        return repo + "/fork-pulls", dict(fields, title=args.title, body=args.body)
    return f"{repo}/pulls/{args.number}/fork-revisions", fields


def version(value):
    return type(value) is int and 0 <= value < 10**18


def permissions(data, flags, args):
    identity = getattr(args, "identity", None)
    if not all(type(data[k]) is bool for k in flags):
        return False
    if args.anonymous or (identity and identity["scope"] == "read"):
        return not any(data[k] for k in flags)
    if identity and identity["scope"] == "write":
        return not (data.get("can_administer") or data.get("can_propose"))
    return True


def community(data, args):
    return (
        data.keys() == {"outside", "version", "visibility", "visibility_version", *COMMUNITY_FLAGS}
        and type(data["outside"]) is bool
        and version(data["version"])
        and version(data["visibility_version"])
        and data["visibility"] in ("private", "public")
        and permissions(data, COMMUNITY_FLAGS, args)
        and (not args.anonymous or data["visibility"] == "public")
        and (not data["can_administer"] or data["can_post"])
        and (
            not data["can_propose"]
            or data["can_post"]
            and data["outside"]
            and data["visibility"] == "public"
        )
    )


def event(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "repo_id", "kind", "number", "actor", "created_at"}
        and all(positive(row[k]) for k in ("id", "repo_id", "number"))
        and row["kind"] in EVENTS
        and slug(row["actor"])
        and timestamp(row["created_at"])
    )


def summary(row, fields=SUMMARY):
    return (
        isinstance(row, dict)
        and row.keys() == fields
        and positive(row["number"])
        and row["category"] in CATEGORIES
        and row["state"] in ("open", "closed")
        and timestamp(row["created_at"])
        and slug(row["author"])
        and version(row["version"])
        and version(row["replies"])
        and row["replies"] <= min(row["version"], 100)
        and type(row["hidden"]) is bool
        and (row["title"] is None if row["hidden"] else text(row["title"], 200))
        and (
            row["answer_id"] is None
            or (
                positive(row["answer_id"])
                and row["category"] == "qna"
                and row["replies"] > 0
                and not row["hidden"]
            )
        )
    )


def message(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "author", "created_at", "body", "hidden"}
        and positive(row["id"])
        and slug(row["author"])
        and timestamp(row["created_at"])
        and type(row["hidden"]) is bool
        and (row["body"] is None if row["hidden"] else text(row["body"], 4000))
    )


def topic(data, args):
    if not (
        summary(data, DETAIL)
        and data["number"] == args.number
        and permissions(data, TOPIC_FLAGS, args)
    ):
        return False
    if data["hidden"] or data["state"] == "closed":
        if data["can_reply"] or data["can_answer"]:
            return False
    if data["hidden"]:
        return data["body"] is None and data["messages"] == []
    replies = data["messages"]
    return (
        text(data["body"], 4000)
        and (not data["can_answer"] or data["category"] == "qna")
        and items(replies, message, limit=data["replies"])
        and len(replies) == data["replies"]
        and all(a["id"] < b["id"] for a, b in zip(replies, replies[1:], strict=False))
        and (
            data["answer_id"] is None
            or any(row["id"] == data["answer_id"] and not row["hidden"] for row in replies)
        )
    )


def page(data, before, *, inbox=False, category=None, state=None, q=None):
    rows, cursor = data["items"], data["next"]
    if data.keys() != {"items", "next"} or not items(rows, event if inbox else summary, limit=25):
        return False
    for row in rows:
        key = row["id" if inbox else "number"]
        if before is not None and key >= before:
            return False
        before = key
        if not inbox and (
            category
            and row["category"] != category
            or state
            and row["state"] != state
            or q
            and (row["hidden"] or not re.search(re.escape(q), row["title"], re.ASCII | re.I))
        ):
            return False
    return cursor is None or (
        positive(cursor) and len(rows) == 25 and cursor == before and cursor > 1
    )


def sources(data, repo_id):
    def source(row):
        return (
            isinstance(row, dict)
            and row.keys() == {"id", "name"}
            and positive(row["id"])
            and row["id"] != repo_id
            and slug(row["name"])
        )

    return data.keys() == {"items"} and ordered(data["items"], "id", source)


def preview(data, args):
    pins = ("base_oid", "head_oid", "merge_base_oid")
    return (
        data.keys()
        == {
            "source_id",
            "base",
            "head",
            *pins,
            "visibility_version",
            "source_visibility_version",
            "upstream_name",
            "generation",
            "files",
        }
        and positive(data["source_id"])
        and data["source_id"] == args.source != args.id
        and data["base"] == args.base
        and data["head"] == args.head
        and all(gp_response.branch_name(data[k], limit=4096) for k in ("base", "head"))
        and all(sha1(data[key]) and data[key] != "0" * 40 for key in pins)
        and data["head_oid"] not in (data["base_oid"], data["merge_base_oid"])
        and version(data["visibility_version"])
        and slug(data["upstream_name"])
        and version(data["source_visibility_version"])
        and version(data["generation"])
        and (data["generation"] > 0) == bool(args.number)
        and items(
            data["files"],
            lambda path: relative_path(path) and len(path.encode()) <= 16384,
            limit=500,
        )
        and bool(data["files"])
        and data["files"] == sorted(set(data["files"]))
    )


def api_read(template, args, params, data, identity):
    parts = args.path.split("/")
    values = Namespace(
        action=READS[template],
        anonymous=args.anonymous,
        identity=identity,
        before=None,
        number=None,
    )
    if template != "/community-inbox":
        values.id = int(parts[2])
    if values.action in ("discussion_show", "detail"):
        values.number = int(parts[-1])
    if values.action == "detail":
        return gp_response.validate(values, data, None)
    if values.action in ("discussion_list", "community_inbox"):
        values.category = params.get("category")
        values.state = params.get("state")
        values.q = params.get("q", "").strip()
    for field, key in (("before", "before"), ("number", "number"), ("source", "source_id")):
        if key in params:
            if not re.fullmatch(r"[1-9][0-9]{0,17}", params[key]):
                return False
            setattr(values, field, int(params[key]))
    if values.action == "fork_preview":
        if not {"source_id", "head", "base"} <= params.keys():
            return False
        values.head, values.base = params["head"], params["base"]
    return validate(values, data)


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        match args.action:
            case "community_show":
                return community(data, args)
            case "community_inbox":
                scope = args.identity and args.identity["repo_id"]
                return page(data, args.before, inbox=True) and (
                    scope is None or all(event["repo_id"] == scope for event in data["items"])
                )
            case "discussion_list":
                return page(data, args.before, **filters(args))
            case "discussion_show":
                return topic(data, args)
            case "discussion_create":
                return data.keys() == {"number"} and positive(data["number"])
            case "discussion_reply":
                return data.keys() == {"id"} and positive(data["id"])
            case "fork_sources":
                return sources(data, args.id)
            case "fork_preview":
                return preview(data, args)
            case "fork_create" | "fork_update":
                return (
                    data.keys() == {"number", "generation", "head_oid"}
                    and positive(data["number"])
                    and (args.action == "fork_create" or data["number"] == args.number)
                    and positive(data["generation"])
                    and data["generation"] == args.generation + 1
                    and data["head_oid"] == args.head_oid
                )
            case _:
                return data.keys() == {"ok"} and data["ok"] is True
    except (KeyError, TypeError, ValueError):
        return False


def selection(args):
    return (
        f"--source {args.source} --base={shell_argument(args.base)} "
        f"--head={shell_argument(args.head)}"
    )


def preview_command(args):
    number = getattr(args, "number", None)
    return command(
        args,
        f"pr preview-fork {args.id} {selection(args)}" + (f" --number {number}" if number else ""),
    )


def warning(args):
    if args.action in ("fork_create", "fork_update"):
        return (
            f"{DISCLOSURE} Upstream {args.id} {args.upstream_name} {safe(args.base)} at {args.base_oid}. "
            f"Fork {args.source} {safe(args.head)} at {args.head_oid}. "
            f"Visibility versions {args.visibility_version} and {args.source_visibility_version}. "
            f"Generation {args.generation}."
        )
    if args.action == "community_set":
        if args.outside == "true":
            return "When public, this project will accept discussions and fork proposals from signed-in visitors."
        return "Stops outside participation and new fork revisions. Existing discussions and published history remain readable."
    if args.action in ("discussion_create", "discussion_reply"):
        return f"Repository {args.id} readers can see this post. Confirmed visibility version {args.visibility_version}."


def hint(args, status, code):
    if code == "request_id_conflict":
        return " Check the original submission. Use a new UUID only for a different action."
    if status == 404 and code == "not_found":
        return (
            " Check the requested item. This server may not support discussions and fork proposals."
        )
    if args.action == "community_inbox":
        return ""
    if code in ("community_changed", "community_closed"):
        return (
            " Check outside participation with " + command(args, f"community show {args.id}") + "."
        )
    if args.action.startswith("fork_"):
        if code == "fork_not_found":
            return " Check your direct forks with " + command(args, f"pr sources {args.id}") + "."
        if code in ("visibility_changed", "revision_changed", "ref_not_found") and hasattr(
            args, "source"
        ):
            return f" Review both audiences and commits with {preview_command(args)} before confirming a new submission."
        if code == "proposal_unavailable" and getattr(args, "number", None):
            return (
                " Check the current proposal with "
                + command(args, f"pr show {args.id} {args.number}")
                + "."
            )
        if code == "forbidden":
            if getattr(args, "number", None):
                return " Use the original author's unrestricted account."
            return " Use an unrestricted account that owns a direct fork."
    if code == "visibility_changed":
        return (
            " Review the audience and visibility_version with "
            + command(args, f"community show {args.id}")
            + "."
        )
    if code in ("discussion_changed", "discussion_unavailable") and hasattr(args, "number"):
        return (
            " Check the state and version with "
            + command(args, f"discussion show {args.id} {args.number}")
            + "."
        )
    return ""


def refresh(args, receipt, client):
    # A replay may acknowledge a previous revision. Its receipt stays valid even if
    # the current pull is different or cannot be read after publication.
    number = receipt["number"]
    lookup = Namespace(
        action="detail", id=args.id, number=number, anonymous=False, identity=client.identity
    )
    retry = command(args, f"pr show {args.id} {number}")
    try:
        row = client.api(f"/repos/{args.id}/pulls/{number}", action="detail")
        if not gp_response.validate(lookup, row, client.origin) or "fork" not in row:
            raise Failure("invalid_response", "Invalid proposal detail.")
        fork = row["fork"]
        if (
            row["base"] != args.base
            or fork["branch"] != args.head
            or fork["source_id"] not in (None, args.source)
            or fork["head_oid"] != receipt["head_oid"]
            or fork["ref"] != f"refs/git-platform/proposals/{number}/{receipt['generation']}"
        ):
            status = "The current proposal differs from this receipt."
        elif not fork["ready"]:
            status = "Import pending."
        else:
            return
    except (Failure, KeyboardInterrupt):
        status = "Could not verify the current proposal."
    warning = f"Publication acknowledged. {status} Check {retry}. Do not submit again."
    print(json.dumps(dict(warning=warning)) if args.json else warning, file=sys.stderr)


def topic_line(row):
    title = "[hidden topic]" if row["hidden"] else safe(row["title"])
    count = "1 reply" if row["replies"] == 1 else f"{row['replies']} replies"
    return (
        f"#{row['number']}  {title}  {row['category']}  {row['state']}  "
        f"by {row['author']}  {row['created_at']}  {count}  version {row['version']}"
    )


def link(origin, repo, number, *, pull=False):
    collection = "pulls" if pull else "discussions"
    return f"{origin}/repos/{repo}/{collection}/{number}"


def listing(args, data, origin):
    lines = []
    if args.action == "community_inbox":
        more = "community inbox"
        for row in data["items"]:
            url = link(origin, row["repo_id"], row["number"], pull=row["kind"].startswith("fork_"))
            lines.append(f"{row['id']}  {row['kind']}  {row['actor']}  {row['created_at']}  {url}")
        if not lines:
            return "No community activity."
    else:
        more = f"discussion list {args.id}" + "".join(
            f" --{k}={shell_argument(v)}" for k, v in filters(args).items()
        )
        for row in data["items"]:
            lines.append(topic_line(row))
            if row["answer_id"]:
                lines.append(
                    f"Accepted answer  {link(origin, args.id, row['number'])}#reply-{row['answer_id']}"
                )
        if not lines:
            return "No matching discussions."
    if data["next"]:
        lines.append("Next page  " + command(args, f"{more} --before {data['next']}"))
    return "\n".join(lines)


def capabilities(data, flags):
    return "  ".join(f"{flag} {'yes' if data[flag] else 'no'}" for flag in flags)


def topic_block(args, data, origin):
    url = link(origin, args.id, args.number)
    lines = [topic_line(data), url, capabilities(data, TOPIC_FLAGS)]
    if not data["hidden"]:
        lines.append(body_block(data["body"]))
    if data["answer_id"]:
        lines.append(f"Accepted answer  {url}#reply-{data['answer_id']}")
    for row in data["messages"]:
        lines.append(
            f"Reply {row['id']} by {row['author']}  {row['created_at']}  {url}#reply-{row['id']}"
        )
        lines.append("  [hidden reply]" if row["hidden"] else body_block(row["body"]))
        if row["hidden"] and data["can_moderate"]:
            lines.append(
                command(
                    args,
                    f"discussion restore {args.id} {args.number} "
                    f"--reply {row['id']} --version {data['version']}",
                )
            )
    if data["can_reply"]:
        lines.append(
            "Check the audience before replying with " + command(args, f"community show {args.id}")
        )
    if data["can_moderate"] and data["hidden"]:
        lines.append(
            command(args, f"discussion restore {args.id} {args.number} --version {data['version']}")
        )
    return "\n".join(lines)


def preview_block(args, data):
    if args.number:
        action = f"pr update-fork {args.id} {args.number} --generation {data['generation']}"
    else:
        action = f"pr create-fork {args.id} --title TITLE --body BODY"
    flags = " ".join(
        f"--{key.replace('_', '-')} {data[key]}"
        for key in (
            "upstream_name",
            "base_oid",
            "head_oid",
            "visibility_version",
            "source_visibility_version",
        )
    )
    return "\n".join(
        [
            f"Upstream {args.id}  {data['upstream_name']}  {safe(args.base)}  {data['base_oid']}  visibility version {data['visibility_version']}",
            f"Fork {args.source}  {safe(args.head)}  {data['head_oid']}  visibility version {data['source_visibility_version']}",
            f"Merge base {data['merge_base_oid']}  generation {data['generation']}",
            "Changed files",
            *("  " + safe(path) for path in data["files"]),
            DISCLOSURE,
            command(args, f"{action} {selection(args)} {flags} --confirm-publish-history"),
        ]
    )


def human(args, data, origin):
    match args.action:
        case "community_show":
            return (
                f"Repository {args.id}  {data['visibility']}  visibility_version {data['visibility_version']}\n"
                f"Outside participation {'enabled' if data['outside'] else 'disabled'}  version {data['version']}\n"
                + capabilities(data, COMMUNITY_FLAGS)
            )
        case "community_set":
            return "Setting acknowledged. Check " + command(args, f"community show {args.id}")
        case "community_inbox" | "discussion_list":
            return listing(args, data, origin)
        case "discussion_show":
            return topic_block(args, data, origin)
        case "discussion_create":
            return "Discussion created. Check " + command(
                args, f"discussion show {args.id} {data['number']}"
            )
        case "discussion_reply":
            return f"Reply {data['id']}  {link(origin, args.id, args.number)}#reply-{data['id']}"
        case "fork_sources":
            return "\n".join(
                f"{row['id']}  {row['name']}" for row in data["items"]
            ) or "No direct forks. Create one with " + command(args, f"repo fork {args.id} NAME")
        case "fork_preview":
            return preview_block(args, data)
        case "fork_create" | "fork_update":
            return (
                f"Publication acknowledged for PR #{data['number']}  generation {data['generation']}  {data['head_oid']}\n"
                + command(args, f"pr show {args.id} {data['number']}")
            )
        case _:
            return "Request acknowledged. Check " + command(
                args, f"discussion show {args.id} {args.number}"
            )
