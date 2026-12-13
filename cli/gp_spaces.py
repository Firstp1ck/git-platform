"""Prepare, verify and display Hybrid repository operations."""

import json
import os
from argparse import Namespace
from urllib.parse import urlencode

import gp_space_response as wire
from gp_accounts import SPACE_TOKEN
from gp_api import read_object
from gp_http import Failure, invalid
from gp_response import command, relative_path, safe, slug
from gp_response import human as ordinary
from gp_transfer import UsageError

ACTIONS = wire.ACTIONS
ROLES = wire.ROLES


def preview_input(args):
    match args.action:
        case "space_plan":
            return read_object(args.input)
        case "space_create":
            return dict(name=args.name, base=args.base or "")
        case "space_invite":
            return dict(user=args.user or "", team=args.team or "", role=args.role)
        case "space_rule":
            return dict(
                branch=args.branch,
                base=args.base,
                paths=args.path,
                pushers=args.pusher,
                additions=args.additions,
                deletions=args.deletions,
            )
        case "space_consent":
            return dict(token_id=str(args.token_id))
        case "space_pause":
            return dict(rule_id=str(args.rule_id))


def endpoint(args):
    if args.action == "space_repository":
        if not slug(args.name):
            raise UsageError("Use a lowercase repository slug.")
        return "/api/v1/repositories", dict(name=args.name, mode=args.mode)
    root = f"/api/v1/repos/{args.id}"
    args.space = getattr(args, "space", None)
    space = f"{root}/spaces/{args.space}"
    values = preview_input(args)
    if values is not None:
        args.kind = getattr(args, "kind", args.action.removeprefix("space_"))
        args.action = "space_plan"
        try:
            if not wire.valid_input(args.kind, args.space, values):
                raise UsageError("Check the action, --space and exact input fields for this plan.")
            encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
            if SPACE_TOKEN.search(encoded):
                raise UsageError("Keep space Git credentials out of management plans.")
            encoded.encode()
        except (UnicodeError, RecursionError) as error:
            raise UsageError("Invalid UTF-8 plan data.") from error
        return root + "/space-preview", dict(
            action=args.kind, space=args.space or "", input=encoded
        )
    match args.action:
        case "space_mode":
            return root + "/mode", None
        case "space_list":
            return root + "/spaces", None
        case "space_confirm":
            if not wire.digest(args.sha256):
                raise UsageError("Use the exact lowercase SHA-256 from the plan.")
            return root + "/space-confirm", dict(plan=args.plan, sha256=args.sha256)
        case "space_show" | "space_access":
            return space, None
        case "space_tree" | "space_blob":
            if (args.path or args.action == "space_blob") and (
                not relative_path(args.path) or len(args.path.encode()) > 16384
            ):
                raise UsageError("Use a repository-relative path.")
            query = urlencode(dict(ref=args.ref, path=args.path))
            return space + "/" + args.action.removeprefix("space_") + "?" + query, None
        case "space_upload":
            return space + "/files", dict(version=str(args.version))
        case "space_download":
            return f"{space}/files/{args.file_id}", None
        case "space_withdraw":
            return f"{space}/files/{args.file_id}/withdraw", dict(version=str(args.version))
        case "space_revoke":
            return f"{space}/tokens/{args.token_id}/revoke", dict(version=str(args.version))
        case "space_pull":
            return f"{space}/pulls/{args.number}", None
        case "space_pr_create" | "space_pr_action":
            if not wire.valid_body(getattr(args, "decision", "create"), args.body):
                raise UsageError(
                    "Check the review body. Use up to 16,000 characters, a nonblank "
                    "comment or change request, and no body for close, reopen or merge."
                )
            payload = dict(
                version=str(args.version),
                base_oid=args.base_oid,
                head_oid=args.head_oid,
                body=args.body,
            )
            if args.action == "space_pr_create":
                if args.base == args.head:
                    raise UsageError("Choose two different private branches.")
                payload.update(base=args.base, head=args.head, title=args.title)
                return space + "/pulls", payload
            payload.update(generation=str(args.generation), action=args.decision)
            return f"{space}/pulls/{args.number}/actions", payload
        case "space_branches" | "space_files" | "space_pulls" | "space_status" | "space_audit":
            return space + "/" + args.action.removeprefix("space_"), None
    raise UsageError("Unknown space operation.")


MESSAGES = {
    "invalid_input": "Check the fields for this operation.",
    "space_changed": "The audience or policy changed. Check gp space access and review the new version before using a fresh request ID.",
    "revision_changed": "Review both private tips and the current PR generation before submitting a new decision.",
    "mode_changed": "Repository mode changed. Check gp repo mode and preview again.",
    "plan_changed": "Plan expired or changed. Preview and review a new plan.",
    "policy_conflict": "Check the current scope and publication rules.",
    "request_id_conflict": "This request ID belongs to different input. Check the original receipt.",
    "file_removed": "The file was withdrawn. Existing downloads remain.",
    "hybrid_disabled": "Hybrid storage is disabled on this host.",
    "service_unavailable": "The host could not finish this operation. Check its status.",
    "limit_exceeded": "The request or response exceeded a host limit.",
    "rate_limited": "Try again later.",
    "redirect": "Refused HTTP redirect.",
    "not_found": "Check access and IDs. Older hosts may lack Hybrid support.",
    "forbidden": "Check permissions and use an unrestricted account token for private work.",
    "invalid_credentials": "Check the selected account credential.",
    "ref_not_found": "Check the private branch.",
    "path_not_found": "Check the private file path.",
    "http_error": "Server returned no valid API error.",
}


def problem(status, code):
    # Private server diagnostics may echo user input, even on read failures.
    if code not in MESSAGES:
        code = {401: "invalid_credentials", 403: "forbidden", 404: "not_found"}.get(
            status, "http_error"
        )
    detail = MESSAGES[code]
    if status == 404 and code == "http_error":
        detail = MESSAGES["not_found"]
    return code, detail


def contains_credential(args, data):
    rendered = json.dumps(data, ensure_ascii=False)
    rendered.encode()
    key = "GIT_PLATFORM_TOKEN" + ("_" + args.account if args.account else "")
    token = os.environ.get(key)
    return SPACE_TOKEN.search(rendered) or (token and len(token) >= 8 and token in rendered)


def validate(args, data, origin):
    try:
        return (
            isinstance(data, dict)
            and wire.valid(args, data, origin)
            and not contains_credential(args, data)
        )
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return False


def lookup(args, client, action, path):
    selected = Namespace(**vars(args))
    selected.action = action
    try:
        data = client.api(path)
    except Failure as error:
        if error.status:
            error.code, error.detail = problem(error.status, error.code)
        raise
    if not validate(selected, data, client.origin):
        raise invalid()
    return data


def authorize(args, client):
    if args.action == "space_mode" and not (client.name and client.token):
        return
    try:
        args.identity = client.verify()
    except Failure as error:
        if error.status:
            error.code, error.detail = problem(error.status, error.code)
        raise
    if args.action == "space_mode":
        return
    if args.identity["scope"] != "account":
        raise UsageError("Use an unrestricted account token for Hybrid operations.")
    if args.action == "space_confirm" and args.kind:
        plan = lookup(args, client, "space_plan", f"/repos/{args.id}/space-plans/{args.plan}")
        if plan["plan"] != args.plan or plan["sha256"] != args.sha256:
            raise invalid("Plan or digest mismatch. Review a fresh preview.")


def warning(args):
    if args.action == "space_repository":
        return f"Create a {args.mode} repository."
    if args.action == "space_confirm":
        return "Apply the exact reviewed decision. Use the same account for any retry."
    return (
        f"Private space version {args.version}. Check the current audience before a new decision."
    )


def access(data):
    lines = [
        f"Private space {safe(data['name'])}  {data['id']}  {data['role']}  version {data['version']}",
        data["clone_url"],
        "Everyone listed can read all retained history and reviews.",
    ]
    for seat in data["members"]:
        team = " " + seat["team"] if seat["team"] else ""
        lines.append(f"  {seat['user']}  {seat['role']}  {seat['source']}{team}")
    for row in data["publishers"]:
        lines.append(f"Publisher {row['user']} for {safe(row['base'])}")
    for rule in data["rules"]:
        state = "Automatic publication" if rule["active"] else "Paused"
        lines.append(
            f"{state} #{rule['id']}  {safe(rule['branch'])} -> public {safe(rule['base'])} "
            f"by {rule['publisher']}  paths {json.dumps(rule['paths'])}  "
            f"pushers {', '.join(rule['pushers'])}  additions {rule['additions']}  deletions {rule['deletions']}"
        )
    for token in data["tokens"]:
        lines.append(
            f"Git token {token['id']}  {token['scope']}  version {token['version']}  {token['issuance_id']}"
        )
    return "\n".join(lines)


def file_line(row):
    state = "withdrawn" if row["removed_at"] else "active"
    return f"{row['id']}  {row['filename']}  {row['size']} bytes  {row['sha256']}  {state}  {row['author']}  {row['created_at']}"


def pull_line(row):
    return (
        f"#{row['number']}  {safe(row['title'])}  {row['state']}  by {row['author']}  "
        f"{safe(row['head'])} -> {safe(row['base'])}  generation {row['generation']}"
    )


def human(args, data, origin):
    match args.action:
        case "space_repository":
            return f"Created {args.mode} repository {data['id']}."
        case "space_mode":
            return (
                f"{data['mode']}  version {data['version']}  Hybrid enabled {data['enabled']}  "
                f"can create spaces {data['can_create']}  acknowledged {data['acknowledged']}\n"
                f"Delegates {json.dumps(data['delegates'])}\nPublic branches {json.dumps(data['branches'])}\n"
                f"Public paths {json.dumps(data['paths'])}"
            )
        case "space_plan":
            target = data["project"] + ("  " + data["space"] if data["space"] else "")
            confirm = command(
                args, f"space confirm {args.id} --plan {data['plan']} --sha256 {data['sha256']}"
            )
            return "\n".join(
                [
                    f"Review {args.kind} as {data['actor']} on {origin}  {target}",
                    *(f"  {safe(line)}" for line in data["details"]),
                    "Readers  " + ", ".join(data["readers"]),
                    f"Expires {data['expires_at']}. To accept this decision run",
                    confirm,
                ]
            )
        case "space_confirm":
            return "Confirmed." + (f" Space {data['space']}" if data["space"] else "")
        case "space_list":
            return (
                "\n".join(
                    f"{r['id']}  {safe(r['name'])}  {r['role']}  version {r['version']}"
                    + ("  sealed" if r["sealed"] else "")
                    for r in data["items"]
                )
                or "No visible spaces."
            )
        case "space_show" | "space_access":
            return (
                access(data)
                + f"\nIssue a Git token in the browser at {origin}/repos/{args.id}/spaces/{args.space}"
            )
        case "space_files":
            return "\n".join(map(file_line, data["items"])) or "No files."
        case "space_upload":
            return f"Private file {data['id']}"
        case "space_download":
            return f"Verified and saved to {safe(args.output)}\n{file_line(data)}"
        case "space_branches" | "space_tree" | "space_blob":
            return ordinary(Namespace(action=args.action.removeprefix("space_")), data)
        case "space_pulls":
            return "\n".join(map(pull_line, data["items"])) or "No private pull requests."
        case "space_pr_create":
            return f"Private pull request #{data['number']}"
        case "space_pull":
            lines = [pull_line(data), safe(data["body"], multiline=True)]
            if data["patch"] is None:
                lines.append("Comparison unavailable.")
            else:
                lines.extend(
                    [
                        f"Base {data['base_oid']}  head {data['head_oid']}",
                        *map(safe, data["files"]),
                        safe(data["patch"], multiline=True),
                    ]
                )
            for c in data["comments"]:
                lines.append(
                    f"{c['author']}  {c['action']}  generation {c['generation']}  "
                    f"{c['base_oid']}  {c['head_oid']}  {c['created_at']}\n"
                    + safe(c["body"], multiline=True)
                )
            return "\n".join(lines)
        case "space_status":
            lines = [
                "Latest 50 private updates across all branches, filtered locally."
                if args.branch
                else "Latest 50 private updates across all branches."
            ]
            for row in data["items"]:
                note = (
                    " Public disclosure may already have happened."
                    if row["state"] in ("authorized", "installed", "recovery_required")
                    else ""
                )
                pr = f"  public PR #{row['pull']}" if row["pull"] else ""
                lines.append(
                    f"{row['sequence']}  {row['created_at']}  {safe(row['branch'])}  {row['oid']}  "
                    f"{row['state']}  {safe(row['detail'])}{pr}  {row['public_oid'] or ''}{note}"
                )
            return "\n".join(lines) if data["items"] else lines[0] + "\nNo matching updates."
        case "space_audit":
            return (
                "\n".join(
                    f"{row['created_at']}  {row['actor'] or 'operator'}  {safe(row['action'])}  "
                    f"{safe(row['detail'])}"
                    for row in data["items"]
                )
                or "No events."
            )
    return "Request acknowledged."
