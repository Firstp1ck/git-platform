"""Repository events and declared contributions."""

import re
import uuid

from gp_response import (
    body_block,
    branch_name,
    check_name,
    dns_host,
    items,
    ordered,
    page,
    page_lines,
    positive,
    safe,
    sha1,
    slug,
    text,
    timestamp,
)
from gp_transfer import UsageError

EVENTS = ("issue.opened", "pull.opened", "pull.merged", "release.published", "run.completed")
STATUSES = ("waiting", "sending", "delivered", "failed", "stopped")
MODES = ("decline", "hold", "allow")
STATES = ("pending", "accepted", "rejected")
VISIBILITY = ("public", "private")
PINS = ("base", "head", "base_oid", "head_oid")
TARGET = {"name", "origin", "generation"}
DELIVERY = {
    "id",
    "hook",
    "name",
    "delivery",
    "event",
    "occurred_at",
    "subject_id",
    "oid",
    "status",
    "attempt_count",
    "last",
    "next_at",
}
CONTRIBUTION = {
    "id",
    "kind",
    "tool",
    "sponsor",
    "title",
    "visibility",
    "state",
    "number",
    "created_at",
}


def handles(action):
    return action.startswith(("hook_", "contribution_"))


def filters(args):
    keys = ("hook", "status") if args.action == "hook_deliveries" else ("state",)
    return {key: getattr(args, key) for key in keys if getattr(args, key) is not None}


def origin(value):
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r"https://([a-z0-9.-]{1,253})", value)
    return bool(match and dns_host(match[1]))


def revision(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def event_set(values):
    return (
        items(values, lambda event: event in EVENTS, limit=len(EVENTS))
        and bool(values)
        and len(values) == len(set(values))
    )


def subscription_fields(args):
    if args.generation > 2_147_483_647:
        raise UsageError("Expected a destination generation up to 2147483647.")
    if not origin(args.origin):
        raise UsageError("Expected https:// followed by the exact lowercase DNS name.")
    if not revision(args.revision):
        raise UsageError("Expected a 64-digit lowercase hexadecimal destination revision.")
    if not event_set(args.events.split(",")):
        raise UsageError("Select one or more distinct events. See gp hook subscribe --help.")
    return dict(
        name=args.name,
        generation=str(args.generation),
        origin=args.origin,
        revision=args.revision,
        events=args.events,
        visibility=args.visibility,
        visibility_version=args.visibility_version,
    )


def body_limit(kind):
    return 4000 if kind == "issue" else 16000


def submission_fields(args):
    fields = dict(
        kind=args.kind,
        tool=args.tool,
        title=args.title,
        body=args.body,
        visibility=args.visibility,
        visibility_version=args.visibility_version,
        version=args.version,
    )
    if len(args.body) > body_limit(args.kind):
        raise UsageError(f"Expected at most {body_limit(args.kind):,} characters in --body.")
    pins = {key: getattr(args, key) for key in PINS if getattr(args, key) is not None}
    if args.kind == "pull":
        if len(pins) != len(PINS) or args.base == args.head:
            raise UsageError(
                "Supply distinct --base and --head branches and both --base-oid and --head-oid."
            )
        fields.update(pins)
    elif pins:
        raise UsageError("Branch names and tips are only valid for a pull.")
    return fields


def audience(data):
    version = data["visibility_version"]
    return data["visibility"] in VISIBILITY and type(version) is int and 0 <= version < 10**18


def target(row):
    return (
        check_name(row["name"])
        and positive(row["generation"])
        and row["generation"] <= 2_147_483_647
        and origin(row["origin"])
    )


def destination(row):
    return (
        isinstance(row, dict)
        and row.keys() == TARGET | {"revision"}
        and target(row)
        and revision(row["revision"])
    )


def subscription(row):
    return (
        isinstance(row, dict)
        and row.keys()
        == TARGET | {"id", "events", "visibility", "active", "missed", "last_missed_at"}
        and positive(row["id"])
        and target(row)
        and event_set(row["events"])
        and row["events"] == sorted(row["events"])
        and row["visibility"] in VISIBILITY
        and type(row["active"]) is bool
        and type(row["missed"]) is int
        and row["missed"] >= 0
        and (timestamp(row["last_missed_at"]) if row["missed"] else row["last_missed_at"] is None)
    )


def hooks(data):
    if not (
        data.keys()
        == {"configuration", "destinations", "items", "visibility", "visibility_version"}
        and audience(data)
        and data["configuration"] in ("ready", "absent", "invalid")
        and ordered(data["destinations"], "name", destination)
        and len(data["destinations"]) <= 32
        and (data["configuration"] == "ready" or not data["destinations"])
        and ordered(data["items"], "id", subscription)
        and len({row["name"] for row in data["items"]}) == len(data["items"]) <= 32
    ):
        return False
    targets = {row["name"]: row for row in data["destinations"]}
    for row in data["items"]:
        if row["active"]:
            approved = targets.get(row["name"])
            if not approved or row["visibility"] != data["visibility"]:
                return False
            if any(row[key] != approved[key] for key in TARGET):
                return False
    return True


def manifest(data):
    required = {"manifestVersion", "title", "version", "description", "allowedEvents"}
    if not isinstance(data, dict) or data.keys() - {"helpPath"} != required:
        return False
    if "helpPath" in data:
        path = data["helpPath"]
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"/[a-zA-Z0-9/._-]{0,255}", path)
            or "//" in path
            or set(path.split("/")) & {".", ".."}
        ):
            return False
    return (
        type(data["manifestVersion"]) is int
        and data["manifestVersion"] == 1
        and event_set(data["allowedEvents"])
        and all(
            text(data[k], limit) and data[k].isprintable()
            for k, limit in (("title", 80), ("description", 500), ("version", 32))
        )
    )


def extensions(data):
    def binding(row, field):
        return (
            isinstance(row, dict)
            and row.keys() == {"name", "revision", field}
            and check_name(row["name"])
            and revision(row["revision"])
        )

    def service(row):
        return binding(row, "manifest") and (row["manifest"] is None or manifest(row["manifest"]))

    def installed(row):
        return binding(row, "id") and positive(row["id"])

    return (
        data.keys() == {"configuration", "destinations", "subscriptions"}
        and data["configuration"] in ("ready", "absent", "invalid")
        and ordered(data["destinations"], "name", service)
        and len(data["destinations"]) <= 32
        and (data["configuration"] == "ready" or not data["destinations"])
        and ordered(data["subscriptions"], "id", installed)
        and len({row["name"] for row in data["subscriptions"]}) == len(data["subscriptions"]) <= 32
    )


def attempt(row, number):
    if not (
        isinstance(row, dict)
        and row.keys()
        == {"number", "started_at", "finished_at", "outcome", "http_status", "uncertain"}
        and positive(row["number"])
        and row["number"] == number
        and timestamp(row["started_at"])
    ):
        return False
    status = row["http_status"]
    outcome = row["outcome"]
    if outcome == "sending":
        return row["finished_at"] is None and status is None and row["uncertain"] is False
    if not timestamp(row["finished_at"]):
        return False
    if outcome in ("timeout", "transport", "interrupted"):
        return status is None and row["uncertain"] is True
    return (
        type(status) is int
        and 200 <= status <= 599
        and outcome == ("accepted" if status < 300 else "rejected")
        and row["uncertain"] is False
    )


def retryable(row):
    status = row["http_status"]
    return row["uncertain"] or status in (408, 429) or (status is not None and status >= 500)


def delivery(row, *, detail=False):
    if not (
        isinstance(row, dict)
        and row.keys() == (DELIVERY | {"attempts"} if detail else DELIVERY)
        and all(positive(row[key]) for key in ("id", "hook", "subject_id"))
        and check_name(row["name"])
        and isinstance(row["delivery"], str)
        and str(uuid.UUID(row["delivery"])) == row["delivery"]
        and row["event"] in EVENTS
        and (row["oid"] is None if row["event"].endswith(".opened") else sha1(row["oid"]))
        and timestamp(row["occurred_at"])
        and row["status"] in STATUSES
        and (timestamp(row["next_at"]) if row["status"] == "waiting" else row["next_at"] is None)
        and type(row["attempt_count"]) is int
        and 0 <= row["attempt_count"] <= 4
    ):
        return False
    count, last, status = row["attempt_count"], row["last"], row["status"]
    if detail:
        attempts = row["attempts"]
        if not (
            isinstance(attempts, list)
            and len(attempts) == count
            and all(attempt(item, i) for i, item in enumerate(attempts, 1))
            and all(retryable(item) for item in attempts[:-1])
            and (not count or attempts[-1] == last)
        ):
            return False
    if not count:
        return last is None and status in ("waiting", "failed", "stopped")
    if not attempt(last, count):
        return False
    if status == "waiting":
        return count < 4 and retryable(last)
    if status == "sending":
        return last["outcome"] == "sending"
    if status == "delivered":
        return last["outcome"] == "accepted"
    return last["outcome"] not in ("sending", "accepted")


def contribution(row, *, detail=False):
    if not (
        isinstance(row, dict)
        and row.keys() == (CONTRIBUTION | {"body", *PINS} if detail else CONTRIBUTION)
        and positive(row["id"])
        and row["kind"] in ("issue", "pull")
        and check_name(row["tool"])
        and slug(row["sponsor"])
        and text(row["title"], 200)
        and row["visibility"] in VISIBILITY
        and row["state"] in STATES
        and (positive(row["number"]) if row["state"] == "accepted" else row["number"] is None)
        and timestamp(row["created_at"])
    ):
        return False
    if not detail:
        return True
    if not text(row["body"], body_limit(row["kind"]), blank=True):
        return False
    if row["kind"] == "issue":
        return all(row[key] is None for key in PINS)
    return (
        branch_name(row["base"], 4096)
        and branch_name(row["head"], 4096)
        and row["base"] != row["head"]
        and sha1(row["base_oid"])
        and sha1(row["head_oid"])
    )


def validate(args, data):
    if not isinstance(data, dict):
        return False
    try:
        match args.action:
            case "hook_extensions":
                return extensions(data)
            case "hook_list":
                return hooks(data)
            case "hook_deliveries" | "contribution_list":
                expected = filters(args)
                check = delivery if args.action == "hook_deliveries" else contribution
                return page(
                    data, args.before, lambda row: check(row) and expected.items() <= row.items()
                )
            case "hook_show":
                return delivery(data, detail=True) and data["id"] == args.delivery
            case "contribution_policy":
                return (
                    data.keys() == {"version", "mode", "visibility", "visibility_version"}
                    and audience(data)
                    and data["mode"] in MODES
                    and type(data["version"]) is int
                    and 0 <= data["version"] < 10**18
                )
            case "contribution_show":
                return contribution(data, detail=True) and data["id"] == args.contribution
            case "contribution_attribution":
                return data.keys() == {"tool"} and (
                    data["tool"] is None or check_name(data["tool"])
                )
            case "hook_subscribe" | "contribution_submit":
                return data.keys() == {"id"} and positive(data["id"])
            case "hook_remove" | "hook_retry" | "contribution_set_policy" | "contribution_decide":
                return data.keys() == {"ok"} and data["ok"] is True
    except (KeyError, TypeError, ValueError):
        return False
    return False


def warning(args):
    match args.action:
        case "hook_subscribe":
            return (
                f"Subscribe {args.name} generation {args.generation} at {args.origin} "
                f"to {args.events} for {args.visibility} repository {args.id} "
                f"(visibility version {args.visibility_version}). "
                "The receiver gets delivery and repository IDs, event, time, subject ID and "
                "applicable commit ID. Names, messages, files, logs and account data stay private."
            )
        case "hook_remove":
            return f"Remove subscription {args.hook} from repository {args.id}. A transmission already in progress may arrive."
        case "hook_retry":
            return (
                f"Advance the retry of delivery {args.delivery} after attempt {args.attempt}. "
                "The receiver may process the event twice."
            )
        case "contribution_set_policy":
            return f"Set repository {args.id} to {args.mode} at policy version {args.version}. Pending contributions stay pending."
        case "contribution_decide":
            verb = "Publish" if args.decision == "accept" else "Reject"
            return f"{verb} contribution {args.contribution} in repository {args.id}. This decision is final."
        case "contribution_submit":
            pins = ""
            subject = "an issue"
            if args.kind == "pull":
                subject = "a pull request"
                pins = f" Head {safe(args.head)} at {args.head_oid}, base {safe(args.base)} at {args.base_oid}."
            return (
                f"Submit {subject} to {args.visibility} repository {args.id} "
                f"(visibility version {args.visibility_version}, policy version {args.version}).{pins} "
                f"Publication may be immediate and shows you as author with tool {args.tool}. "
                "Logout leaves a pending proposal in place. Revoking this token prevents approval. "
                "For browser submissions, password changes or recovery prevent approval. "
                f"Withdraw with gp contribution decide {args.id} ID reject."
            )


def advice(args, status, code):
    if status == 404 and code == "not_found":
        if args.action == "hook_extensions":
            return " This server may not support extensions. Check gp hook list."
        if args.action == "contribution_attribution":
            return " Attribution unknown. This server may not support declared contributions."
        if args.action in (
            "hook_list",
            "hook_deliveries",
            "contribution_policy",
            "contribution_list",
        ):
            return " This server may not support repository integrations."
    if code == "delivery_unavailable" and args.action == "hook_retry":
        return f" Check gp hook show {args.id} {args.delivery} before another retry."
    if (
        code in ("contribution_stale", "contribution_decided")
        and args.action == "contribution_decide"
    ):
        hint = f" Check gp contribution show {args.id} {args.contribution}."
        if code == "contribution_stale":
            hint += " You can still reject a pending proposal."
        return hint
    if code == "subscription_exists":
        return f" Check gp hook list {args.id} before removing the old subscription."
    if code in (
        "policy_changed",
        "automation_declined",
        "destination_changed",
        "visibility_changed",
    ):
        command = "hook list" if args.action.startswith("hook_") else "contribution policy"
        return f" Check gp {command} {args.id}. Confirm changes with a new request ID."
    if code in ("ref_not_found", "revision_changed"):
        return f" Review both tips with gp branches {args.id} and use a new request ID for changed inputs."
    return ""


def extension_block(data):
    lines = [f"Destination configuration {data['configuration']}"]
    if data["configuration"] != "ready":
        lines.append("New subscriptions and sends are paused. Check with the operator.")
    elif not data["destinations"]:
        lines.append("No destinations configured.")
    for target in data["destinations"]:
        lines.append(f"{target['name']}  revision {target['revision']}")
        service = target["manifest"]
        if service:
            lines.append(f"  {service['title']}  version {service['version']}")
            lines.append(f"  {service['description']}")
        else:
            lines.append("  Plain destination")
        allowed = service["allowedEvents"] if service else EVENTS
        lines.append("  Permitted events  " + ",".join(allowed))
    return "\n".join(lines)


def hook_block(data):
    lines = [
        f"Repository {data['visibility']}  visibility version {data['visibility_version']}",
        f"Destination configuration {data['configuration']}",
    ]
    if data["configuration"] != "ready":
        lines.append("New subscriptions and sends are paused. Check with the operator.")
    for target in data["destinations"]:
        lines.append(
            f"Destination {target['name']}  generation {target['generation']}  {target['origin']}  "
            f"revision {target['revision']}"
        )
    if not data["items"]:
        lines.append("No subscriptions.")
    for row in data["items"]:
        state = "active" if row["active"] else "inactive"
        lines.append(
            f"Hook {row['id']}  {state}  {row['name']}  generation {row['generation']}  "
            f"{row['origin']}  {row['visibility']}  {','.join(row['events'])}  missed {row['missed']}"
        )
        if row["missed"]:
            lines.append(
                f"Last missed at {row['last_missed_at']}. The receiver may need to reconcile its state."
            )
    return "\n".join(lines)


def attempt_line(row):
    line = f"Attempt {row['number']}  {row['started_at']}  {row['outcome']}"
    if row["http_status"] is not None:
        line += f"  HTTP {row['http_status']}"
    if row["finished_at"]:
        line += f"  finished {row['finished_at']}"
    if row["uncertain"]:
        line += "  uncertain, the receiver may have acted"
    return line


def delivery_block(row):
    lines = [
        f"Delivery {row['id']}  {row['delivery']}  {row['status']}  attempts {row['attempt_count']}",
        f"Hook {row['hook']}  {row['name']}  {row['event']}  {row['occurred_at']}  subject {row['subject_id']}",
    ]
    if row["oid"]:
        lines.append(f"Commit {row['oid']}")
    if "attempts" in row:
        lines.extend(map(attempt_line, row["attempts"]))
    elif row["last"]:
        lines.append(attempt_line(row["last"]))
    if row["next_at"]:
        lines.append(f"Next attempt {row['next_at']}")
    return "\n".join(lines)


def contribution_block(args, row):
    lines = [
        f"Contribution {row['id']}  {row['kind']}  {row['state']}  {row['visibility']}  {row['created_at']}",
        f"Sponsor {row['sponsor']}  tool {row['tool']}  {safe(row['title'])}",
    ]
    if row["number"]:
        command = "pr" if row["kind"] == "pull" else "issue"
        lines.append(
            f"Published as {row['kind']} #{row['number']}  gp {command} show {args.id} {row['number']}"
        )
    if "body" in row:
        if row["kind"] == "pull":
            lines.extend(
                f"{key}  {safe(row[key])}  {row[key + '_oid']}" for key in ("base", "head")
            )
        if row["body"]:
            lines.append(body_block(row["body"]))
    return "\n".join(lines)


def human(args, data):
    match args.action:
        case "hook_extensions":
            return extension_block(data)
        case "hook_list":
            return hook_block(data)
        case "hook_deliveries" | "contribution_list":
            flags = "".join(f" --{key}={value}" for key, value in filters(args).items())
            if args.action == "hook_deliveries":
                return page_lines(
                    data, delivery_block, f"hook deliveries {args.id}{flags}", "No deliveries."
                )
            return page_lines(
                data,
                lambda row: contribution_block(args, row),
                f"contribution list {args.id}{flags}",
                "No contributions.",
            )
        case "hook_show":
            return delivery_block(data)
        case "contribution_policy":
            return (
                f"Policy {data['mode']}  version {data['version']}  {data['visibility']}  "
                f"visibility version {data['visibility_version']}"
            )
        case "contribution_show":
            return contribution_block(args, data)
        case "contribution_attribution":
            return f"Declared tool {data['tool']}" if data["tool"] else "No automation declared."
        case "hook_subscribe":
            return f"Subscription ID {data['id']}. Check gp hook list {args.id}."
        case "hook_remove":
            return f"Removal acknowledged. Check gp hook list {args.id}."
        case "hook_retry":
            return f"Retry request acknowledged. Check gp hook show {args.id} {args.delivery}."
        case "contribution_set_policy":
            return f"Request acknowledged. Check gp contribution policy {args.id}."
        case "contribution_submit" | "contribution_decide":
            cid = data["id"] if args.action == "contribution_submit" else args.contribution
            return f"Contribution {cid} acknowledged. Check gp contribution show {args.id} {cid}."
