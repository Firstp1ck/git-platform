"""Read and replace complete Actions environment rules."""

import json
import re

from gp_actions_variables import revision, valid_environment
from gp_response import slug, timestamp
from gp_transfer import UsageError

RETRY = (
    " Keep the original server, account, repository, environment name (including case),"
    " version, reviewer and pattern order, and receiver options."
)
ERRORS = {
    "invalid_credentials": "Check your account credentials.",
    "forbidden": "Members can read environments. Only administrators can change them.",
    "not_found": "Check access, repository and environment name.",
    "invalid_input": "Check the rules, reviewer membership and receiver name.",
    "actions_environment_limit": "A repository can have up to 100 environments.",
    "actions_environment_conflict": "Check the current version with gp actions environment show ID NAME.",
    "actions_receiver_unavailable": "Ask the operator to check the deployment destinations.",
    "request_id_conflict": "That request ID belongs to a different request.",
    "redirect": "Refused HTTP redirect.",
    "service_unavailable": "The service is unavailable.",
}


def problem(status, code):
    if code in ERRORS:
        return code, ERRORS[code]
    if status == 404:
        return "http_error", ERRORS["not_found"]
    return "http_error", "The environment request failed."


def receiver_name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value)


def valid_patterns(policy, patterns):
    if not isinstance(patterns, list):
        return False
    if policy != "selected":
        return policy in ("all", "protected") and not patterns
    return (
        1 <= len(patterns) <= 50
        and all(
            isinstance(pattern, str)
            and re.fullmatch(r"(branch|tag):[^\x00-\x1f\x7f\[\\\ud800-\udfff]{1,255}", pattern)
            for pattern in patterns
        )
        and len(set(patterns)) == len(patterns)
    )


def endpoint(args, root):
    path = root + "/environments"
    if args.action == "actions_environment_list":
        return path, None
    if not valid_environment(args.name):
        raise UsageError(
            "Use 1 to 255 ASCII letters, digits, dots, underscores or hyphens, not only dots."
        )
    path += "/" + args.name
    if args.action == "actions_environment_show":
        return path, None
    delete = args.action == "actions_environment_delete"
    if not re.fullmatch(r"[1-9][0-9]{0,18}", args.version) and (delete or args.version != "0"):
        raise UsageError("Use the current environment version. Only creation accepts zero.")
    if delete:
        return path + "/delete", {"version": args.version}
    if not re.fullmatch(r"0|[1-9][0-9]{0,4}", args.wait_timer) or int(args.wait_timer) > 43200:
        raise UsageError("Use a wait timer of 0 to 43200 minutes.")
    reviewers = args.reviewer or []
    if len(reviewers) > 6 or len(set(reviewers)) != len(reviewers):
        raise UsageError("Choose up to six distinct reviewers.")
    if not valid_patterns(args.branch_policy, args.pattern):
        raise UsageError(
            "Only selected rules take patterns. Specify 1 to 50 distinct branch:GLOB or tag:GLOB"
            " entries with up to 255 characters per glob. Avoid controls, '[' and backslashes."
        )
    # Receipt matching uses the submitted strings, even though reads return sorted rules.
    body = dict(
        version=args.version,
        reviewers=",".join(reviewers),
        wait_timer=args.wait_timer,
        branch_policy=args.branch_policy,
        patterns="\n".join(args.pattern),
    )
    if args.clear_receiver:
        body["receiver"] = ""
    elif args.receiver is not None:
        if not receiver_name(args.receiver):
            raise UsageError("Use a lowercase receiver slug of 1 to 32 characters.")
        body["receiver"] = args.receiver
    return path, body


def rules(row):
    if not isinstance(row, dict) or row.keys() != {
        "name",
        "version",
        "reviewers",
        "wait_timer",
        "branch_policy",
        "patterns",
        "receiver",
        "updated_by",
        "updated_at",
    }:
        return False
    reviewers = row["reviewers"]
    return (
        valid_environment(row["name"])
        and revision(row["version"])
        and isinstance(reviewers, list)
        and len(reviewers) <= 6
        and all(user == "" or slug(user) for user in reviewers)
        and reviewers == sorted(reviewers)
        # Each deleted reviewer leaves a separate empty name.
        and len(set(reviewers) - {""}) == len(reviewers) - reviewers.count("")
        and type(row["wait_timer"]) is int
        and 0 <= row["wait_timer"] <= 43200
        and valid_patterns(row["branch_policy"], row["patterns"])
        and row["patterns"] == sorted(row["patterns"])
        and (row["receiver"] is None or receiver_name(row["receiver"]))
        and slug(row["updated_by"])
        and timestamp(row["updated_at"])
    )


def validate(args, data):
    if args.action == "actions_environment_list":
        rows = data["items"]
        if data.keys() != {"items"} or not isinstance(rows, list) or len(rows) > 100:
            return False
        if not all(map(rules, rows)):
            return False
        names = [row["name"].lower() for row in rows]
        return names == sorted(set(names))
    if not valid_environment(data["name"]) or data["name"].lower() != args.name.lower():
        return False
    if args.action == "actions_environment_show":
        return rules(data)
    if args.action == "actions_environment_delete":
        return data.keys() == {"name", "deleted"} and data["deleted"] is True
    return (
        data.keys() == {"name", "version"}
        and revision(data["version"])
        and data["version"] > int(args.version)
    )


def warning(args):
    target = f"{args.name} in repository {args.id} at version {args.version}"
    if args.action == "actions_environment_delete":
        notice = f"Delete {target}, including its variables and secrets."
    else:
        notice = f"Create {target}." if args.version == "0" else f"Replace all rules for {target}."
        if args.clear_receiver:
            notice += " Remove the receiver."
        elif args.receiver:
            notice += f" Bind the current revision of {args.receiver}."
        elif args.version != "0":
            notice += " Keep the saved receiver binding."
    return notice + " This change invalidates jobs waiting for approval."


def describe(row):
    reviewers = ", ".join(user or "[missing reviewer]" for user in row["reviewers"])
    patterns = "".join(" " + json.dumps(pattern) for pattern in row["patterns"])
    return (
        f"{row['name']}  version {row['version']}  updated by {row['updated_by']} at {row['updated_at']}\n"
        f"  Reviewers {reviewers or 'none'}  wait timer {row['wait_timer']} minutes\n"
        f"  Branch policy {row['branch_policy']}{patterns}\n"
        f"  Receiver {row['receiver'] or 'none'}"
    )


def human(args, data):
    if args.action == "actions_environment_list":
        return "\n".join(map(describe, data["items"])) or "No environments."
    if args.action == "actions_environment_show":
        return describe(data)
    result = (
        "Deleted"
        if args.action == "actions_environment_delete"
        else f"Saved version {data['version']}"
    )
    return f"Receipt for {data['name']}. {result}. A replay can describe an earlier change."
