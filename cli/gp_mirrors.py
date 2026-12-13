"""Owner controls for one-way repository mirrors."""

import json
import re
import sys

from gp_accounts import SPACE_TOKEN
from gp_http import Failure
from gp_response import (
    branch_name,
    check_name,
    command,
    dns_host,
    items,
    ordered,
    safe,
    sha1,
    shell_argument,
    timestamp,
)
from gp_space_response import MODES as MODES
from gp_space_response import digest, project
from gp_transfer import UsageError, deadline

INTERVALS = (0, 3600, 21600, 86400)
MAX_INTEGER = 2**53 - 1
STATES = ("preview_queued", "checking", "review", "sync_queued", "syncing", "active", "paused")
HINTS = {
    "none": "Wait for the worker to check both repositories.",
    "preview": "Review the scope and changes before approving.",
    "synced": "Check both copies before changing the selection.",
    "unchanged": "No updates were needed.",
    "verified": "The destination matched after an interruption. Inspect both copies and preview again.",
    "conflict": "Inspect and align the affected refs manually, then preview again.",
    "protected": "Check branch protections on the destination before another preview.",
    "not_empty": "Create a separate empty destination and set up a new Exact mirror.",
    "missing_source": "Check the selected source branches before another preview.",
    "unavailable": "Check the mode, owner and connection. Reconnect or create a new mirror.",
    "remote_error": "Check remote access and credentials before another preview.",
    "limit": "Check ref and transfer limits. Consider a narrower selection.",
    "interrupted": "Check both copies after the interruption, then preview again.",
    "uncertain": "The destination may have changed. Inspect both copies before another preview.",
    "restored": "Check both copies after restore and request a fresh preview.",
}
MESSAGES = {
    "invalid_input": "Check the mirror fields and confirmations.",
    "invalid_credentials": "Check the selected account credential.",
    "forbidden": "Use the repository owner's unrestricted account token.",
    "repository_not_found": "Check repository access and ID.",
    "not_found": "Check the repository and mirror IDs. Older hosts may lack mirror support.",
    "mirror_busy": "Let the worker finish or ask the operator to run recovery before retrying.",
    "mirror_changed": "Refresh with gp mirror list and review the latest changes.",
    "mirror_unavailable": "Check the mirror state, repository mode and direction.",
    "destination_changed": "Review the current connection with gp mirror list before reconnecting.",
    "mirror_exists": "Check gp mirror list for an existing link to this URL.",
    "request_id_conflict": "This request ID belongs to different input. Check the original receipt.",
    "limit_exceeded": "Check the mirror count, branch selection and input limits.",
    "rate_limited": "Try again later.",
    "service_unavailable": "Check the host and worker status.",
    "redirect": "Refused HTTP redirect.",
    "http_error": "Server returned no recognized mirror error.",
}


def problem(status, code):
    # Even an error code can echo a submitted credential.
    if code not in MESSAGES:
        code = {401: "invalid_credentials", 403: "forbidden", 404: "not_found"}.get(
            status, "http_error"
        )
    return code, MESSAGES[code]


def number(value, minimum=1):
    return type(value) is int and minimum <= value <= MAX_INTEGER


def endpoint_url(value, *, operator):
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r"https://([a-z0-9.-]{1,253})(/[A-Za-z0-9/._-]{1,255})", value)
    if not match:
        return False
    host, path = match.groups()
    return (
        dns_host(host)
        and (operator or "." in host)
        and not set(path[1:].split("/")) & {"", ".", ".."}
        and not re.search(r"/git/spaces/[0-9]+/[0-9a-fA-F]{32}(?:\.git)?(?:/|$)", path)
    )


def selection(names):
    return items(
        names, lambda name: branch_name(name) and not re.search(r"[,\s]", name), limit=32
    ) and len(names) == len(set(names))


def connection(args):
    operator = args.revision is not None
    if not endpoint_url(args.url, operator=operator):
        raise UsageError("Use a clean HTTPS repository URL. Private space routes are forbidden.")
    if operator:
        if not digest(args.revision) or args.username is not None or args.token_stdin:
            raise UsageError(
                "An operator connection requires its full revision and no credentials."
            )
    elif args.username is not None or args.token_stdin:
        if not (args.token_stdin and re.fullmatch(r"[A-Za-z0-9._+@-]{1,128}", args.username or "")):
            raise UsageError("Supply a valid --username with --token-stdin or omit both.")
    return dict(
        url=args.url,
        revision=args.revision or "",
        username=args.username or "",
        token="",
        confirm="preview",
    )


def endpoint(args):
    if not number(args.id):
        raise UsageError("Repository ID exceeds the safe integer range.")
    root = f"/api/v1/repos/{args.id}/mirrors"
    if args.action == "mirror_list":
        return root, None
    if args.action == "mirror_add":
        if not number(args.mode_version) or not number(int(args.visibility_version), 0):
            raise UsageError("Repository version exceeds the safe integer range.")
        if args.direction == "pull" and (args.on_push or args.mode == "hybrid"):
            raise UsageError("Pull cannot use --on-push or target a Hybrid repository.")
        if args.exact != args.new_destination:
            raise UsageError(
                "Use --exact and --new-destination together for a new empty repository."
            )
        if (args.remote is None) != (args.revision is None):
            raise UsageError("Supply both --remote and --revision for an operator connection.")
        if not args.all_branches and not selection(args.branches.split(",")):
            raise UsageError("Choose up to 32 unique, exact branch names without whitespace.")
        fields = connection(args)
        fields.update(
            repository=args.repository,
            mode=args.mode,
            mode_version=str(args.mode_version),
            visibility_version=args.visibility_version,
            direction=args.direction,
            remote=args.remote or "",
            branches="*" if args.all_branches else args.branches,
            tags="yes" if args.tags else "no",
            policy="exact" if args.exact else "preserve",
            interval=args.interval,
            on_push="yes" if args.on_push else "no",
            confirm="new" if args.exact else "preview",
        )
        return root, fields
    if not number(args.link) or not number(args.version):
        raise UsageError("Mirror ID or version exceeds the safe integer range.")
    fields = dict(version=str(args.version))
    if args.action == "mirror_reconnect":
        fields.update(connection(args))
    elif args.action == "mirror_approve":
        if not digest(args.digest):
            raise UsageError("Use the complete lowercase SHA-256 digest from mirror list.")
        fields.update(digest=args.digest, confirm="exact" if args.confirm_exact else "sync")
    return f"{root}/{args.link}/{args.action.removeprefix('mirror_')}", fields


def read_token():
    if sys.stdin is None or sys.stdin.isatty():
        raise UsageError("Pipe a remote access token to --token-stdin.")
    with deadline(15):
        raw = sys.stdin.buffer.read(4096 + 3)
    match = re.fullmatch(rb"([!-~]{1,4096})(?:\r?\n)?", raw)
    if not match:
        raise UsageError("Pipe one remote token of 1 to 4096 printable non-space ASCII characters.")
    return match[1].decode("ascii")


def authorize(args, client, payload):
    try:
        args.identity = client.verify()
    except Failure as error:
        if error.status:
            error.code, error.detail = problem(error.status, error.code)
        raise
    if args.identity["scope"] != "account":
        raise UsageError(MESSAGES["forbidden"])
    if args.action == "mirror_add" and args.repository.split("/")[0] != args.identity["user"]:
        raise UsageError("Select the account that owns the reviewed repository.")
    if getattr(args, "token_stdin", False):
        token = read_token()
        if token == client.token or SPACE_TOKEN.fullmatch(token):
            raise UsageError(
                "Use a dedicated remote token, separate from the platform credentials."
            )
        payload["token"] = token


def moment(value):
    return value is None or (
        isinstance(value, str)
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{3})?Z", value
        )
        and timestamp(value)
    )


def remote(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "url", "direction", "revision"}
        and check_name(row["name"])
        and endpoint_url(row["url"], operator=True)
        and row["direction"] in ("pull", "push")
        and digest(row["revision"])
    )


def change(row, link):
    if not (
        isinstance(row, dict)
        and row.keys() == {"ref", "action", "before", "after"}
        and isinstance(row["ref"], str)
        and all(row[key] is None or sha1(row[key]) for key in ("before", "after"))
    ):
        return False
    ref, action = row["ref"], row["action"]
    tag = ref.startswith("refs/tags/")
    if tag:
        if not link["tags"] or not branch_name(ref.removeprefix("refs/tags/")):
            return False
    else:
        name = ref.removeprefix("refs/heads/")
        if (
            name == ref
            or not branch_name(name)
            or (link["branches"] and name not in link["branches"])
        ):
            return False
    before, after = row["before"], row["after"]
    if action == "conflict":
        return True
    if action == "create":
        return before is None and after is not None
    if action == "advance":
        return not tag and before and after and before != after
    if link["policy"] != "exact":
        return False
    if action == "delete":
        return before is not None and after is None
    return action == "rewrite" and before and after and before != after


def link(row):
    return (
        isinstance(row, dict)
        and row.keys()
        == {
            "id",
            "version",
            "direction",
            "remote",
            "url",
            "branches",
            "tags",
            "policy",
            "interval",
            "on_push",
            "available",
            "state",
            "result",
            "checked_at",
            "next_at",
            "digest",
            "total",
            "changes",
        }
        and number(row["id"])
        and number(row["version"])
        and row["direction"] in ("pull", "push")
        and (row["remote"] == "" or check_name(row["remote"]))
        and endpoint_url(row["url"], operator=bool(row["remote"]))
        and selection(row["branches"])
        and row["branches"] == sorted(row["branches"])
        and all(type(row[key]) is bool for key in ("tags", "on_push", "available"))
        and row["policy"] in ("preserve", "exact")
        and type(row["interval"]) is int
        and row["interval"] in INTERVALS
        and (not row["on_push"] or row["direction"] == "push")
        and row["state"] in STATES
        and row["result"] in HINTS
        and moment(row["checked_at"])
        and moment(row["next_at"])
        and (row["next_at"] is None or row["interval"] != 0)
        and (digest(row["digest"]) if row["state"] == "review" else row["digest"] is None)
        and number(row["total"], 0)
        and ordered(row["changes"], "ref", lambda item: change(item, row))
        and len(row["changes"]) == min(row["total"], 25)
    )


def listing(data, owner):
    if not (
        data.keys()
        == {
            "repository",
            "mode",
            "mode_version",
            "visibility_version",
            "configuration",
            "custom",
            "remotes",
            "items",
        }
        and project(data["repository"])
        and data["repository"].split("/")[0] == owner
        and data["mode"] in MODES
        and number(data["mode_version"])
        and number(data["visibility_version"], 0)
        and data["configuration"] in ("ready", "absent", "invalid")
        and type(data["custom"]) is bool
        and ordered(data["remotes"], "name", remote)
        and len(data["remotes"]) <= 32
        and (data["configuration"] == "ready" or not data["remotes"])
        and ordered(data["items"], "id", link)
        and len(data["items"]) <= 8
    ):
        return False
    remotes = {row["name"]: row for row in data["remotes"]}
    links = data["items"]
    if data["mode"] == "hybrid" and any(
        row["direction"] == "pull" for row in [*links, *data["remotes"]]
    ):
        return False
    if len(links) > 1 and any(row["direction"] == "pull" for row in links):
        return False
    if len({row["url"].removesuffix(".git") for row in links}) != len(links):
        return False
    for row in links:
        if not row["available"]:
            continue
        if not row["remote"]:
            if not data["custom"]:
                return False
            continue
        target = remotes.get(row["remote"])
        if not target or any(target[key] != row[key] for key in ("url", "direction")):
            return False
    return True


def validate(args, data, token):
    if not isinstance(data, dict):
        return False
    if args.action == "mirror_add":
        return data.keys() == {"id"} and number(data["id"])
    if args.action != "mirror_list":
        return data.keys() == {"ok"} and data["ok"] is True
    try:
        if not listing(data, args.identity["user"]):
            return False
        rendered = json.dumps(data, ensure_ascii=False)
        return not SPACE_TOKEN.search(rendered) and not (len(token) >= 8 and token in rendered)
    except (TypeError, ValueError, RecursionError, OverflowError):
        return False


PREVIEW = "The read-only preview contacts the remote and may send a credential."
HISTORY = (
    "Anyone with destination access can read all history reachable from selected tips. "
    "A pull into a public project publishes that history. A private push shares it with the remote."
)
HYBRID = "Selecting all branches on Hybrid includes published review branches before merge."
EXACT = (
    "Exact can rewrite history and delete previously synced branches and tags. "
    "For pull, confirm the source account sees every branch and tag. "
    "For push, confirm the remote protects its current default branch from deletion."
)


def review_warning(data):
    parts = []
    if data["mode"] == "hybrid":
        parts.append(HYBRID)
    reviews = [row for row in data["items"] if row["state"] == "review"]
    if reviews:
        parts.extend([HISTORY, "Approval covers future automatic transfers within this selection."])
        if any(row["tags"] for row in reviews):
            parts.append("Tags can include history outside selected branches.")
        if any(row["policy"] == "exact" for row in reviews):
            parts.append(EXACT)
    return " ".join(parts)


def scope(branches, tags, interval, on_push):
    names = "--branches=" + shell_argument(",".join(branches)) if branches else "--all-branches"
    schedule = f"every {interval}s" if interval else "manual"
    if on_push:
        schedule += " and on push"
    return f"{names}, tags {'all' if tags else 'none'}, {schedule}"


def warning(args):
    if args.action == "mirror_add":
        branches = [] if args.all_branches else args.branches.split(",")
        selection = scope(branches, args.tags, int(args.interval), args.on_push)
        policy = "Exact to a new, empty dedicated destination" if args.exact else "Preserve"
        parts = [
            f"{args.direction} {args.mode} {args.repository} (ID {args.id}) "
            f"{'to' if args.direction == 'push' else 'from'} {args.url}, {selection}, {policy}.",
            PREVIEW,
            HISTORY,
        ]
        if args.tags:
            parts.append("Tags can include history outside selected branches.")
        if args.mode == "hybrid" and args.all_branches:
            parts.append(HYBRID)
        if args.exact:
            parts.append(EXACT)
        return " ".join(parts)
    label = f"Mirror {args.link} in repository {args.id}, version {args.version}."
    match args.action:
        case "mirror_reconnect":
            return f"{label} Reconnect to the same URL {args.url} and keep the baseline. {PREVIEW}"
        case "mirror_preview":
            return f"{label} {PREVIEW}"
        case "mirror_approve":
            policy = EXACT if args.confirm_exact else "Preserve stops on deletions and rewrites."
            return (
                f"{label} Approve {args.digest} and future automatic transfers within the reviewed "
                f"selection. {HISTORY} {policy}"
            )
        case "mirror_sync":
            return f"{label} Queue an approved transfer. {HISTORY}"
        case "mirror_pause":
            return f"{label} Stop future runs. Resume requires another preview and approval."
        case "mirror_remove":
            return f"{label} Remove the link and leave both copies intact."


def human(args, data):
    refresh = command(args, f"mirror list {args.id}")
    if args.action != "mirror_list":
        receipt = (
            f"Mirror ID {data['id']}" if args.action == "mirror_add" else "Request acknowledged"
        )
        return f"{receipt}. Check {refresh} for current status."
    lines = [
        f"--repository {data['repository']} --mode {data['mode']} "
        f"--mode-version {data['mode_version']} --visibility-version {data['visibility_version']}",
        f"Operator configuration {data['configuration']}. "
        f"Owner connections {'enabled' if data['custom'] else 'disabled'}.",
    ]
    for target in data["remotes"]:
        lines.append(
            f"{target['direction']}  --remote {target['name']} --url {target['url']} "
            f"--revision {target['revision']}"
        )
    if not data["items"]:
        lines.append("No mirrors.")
    for row in data["items"]:
        label = f"{row['id']} --version {row['version']}"
        direction = "from" if row["direction"] == "pull" else "to"
        lines.extend(
            [
                f"Mirror {label}  {row['state']}  {row['result']}  "
                f"{'available' if row['available'] else 'unavailable'}",
                f"  {row['direction']} {direction} {row['remote'] or 'owner connection'}  --url {row['url']}",
                f"  {row['policy']}  "
                + scope(row["branches"], row["tags"], row["interval"], row["on_push"]),
                f"  Checked {row['checked_at'] or '-'}  next {row['next_at'] or '-'}",
                f"  Changes {len(row['changes'])} of {row['total']}",
            ]
        )
        for item in row["changes"]:
            lines.append(
                f"    {item['action']} {safe(item['ref'])}  "
                f"{item['before'] or '-'} -> {item['after'] or '-'}"
            )
        if row["digest"]:
            flag = "--confirm-exact" if row["policy"] == "exact" else "--confirm-sync"
            lines.append(f"  --digest {row['digest']} {flag}")
        if not row["available"]:
            lines.append(
                "  Check the connection and repository mode before reconnecting or removing."
            )
        if row["state"] in ("checking", "syncing", "preview_queued", "sync_queued"):
            lines.append("  Wait for the worker. Ask the operator about recovery if it stops.")
        elif row["state"] == "paused":
            lines.append(
                "  Resolve any problems, then preview and approve again or remove the link."
            )
        lines.append("  " + HINTS[row["result"]])
    return "\n".join(lines)
