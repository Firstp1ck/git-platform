"""Repository and environment Actions variables. Only show prints a value."""

import json
import re

from gp_response import slug, timestamp
from gp_transfer import UsageError, checked_bytes

VALUE_BYTES = 48 * 1024
METADATA = {"name", "size", "updated_at", "updated_by"}
RETRY = (
    " Keep the same server, account, repository, scope and version."
    " Preserve the exact case of the variable and environment names in the original command."
)
ERRORS = {
    "invalid_credentials": "Check your account credentials.",
    "forbidden": "Members can read variables. Only administrators can change them.",
    "not_found": "Check access, repository, environment and name. Older servers may lack Actions variables.",
    "invalid_input": "Check the variable name, scope, version and file.",
    "actions_variable_limit": "The variable count or byte limit would be exceeded.",
    "actions_variable_conflict": "Check the current variable version with gp actions variable list ID.",
    "actions_environment_conflict": "Check the current environment version with gp actions variable list ID --environment ENV.",
    "request_id_conflict": "That request ID belongs to a different request." + RETRY,
    "redirect": "Refused HTTP redirect.",
    "service_unavailable": "The service is unavailable.",
}


def problem(status, code):
    # A server error can echo submitted text in either field.
    if code in ERRORS:
        return code, ERRORS[code]
    if status == 404:
        return "http_error", ERRORS["not_found"]
    return "http_error", "The variable request failed."


def valid_name(name):
    return (
        isinstance(name, str)
        and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,127}", name)
        and not name.upper().startswith("GITHUB_")
    )


def valid_environment(name):
    return (
        isinstance(name, str)
        and re.fullmatch(r"[a-zA-Z0-9._-]{1,255}", name)
        and bool(name.strip("."))
    )


def endpoint(args, root):
    if args.environment is not None:
        if not valid_environment(args.environment):
            raise UsageError(
                "Use 1 to 255 ASCII letters, digits, dots, underscores or hyphens. Include at least one character other than a dot."
            )
        root += f"/environments/{args.environment}"
    path = root + "/variables"
    if args.action == "actions_variable_list":
        return path, None
    if not valid_name(args.name):
        raise UsageError(
            "Use up to 128 letters, digits or underscores. A name cannot start with a digit or GITHUB_."
        )
    # The server compares the original endpoint on replay, including case.
    path += "/" + args.name
    if args.action == "actions_variable_show":
        return path, None
    delete = args.action == "actions_variable_delete"
    pattern = r"[1-9][0-9]{0,18}" if args.environment else r"[1-9][0-9]{0,9}"
    create = not delete and not args.environment and args.version == "0"
    if not create and not re.fullmatch(pattern, args.version):
        raise UsageError("Use the current version. Only repository creation accepts zero.")
    if delete:
        return path + "/delete", {"version": args.version}
    raw = checked_bytes(args, VALUE_BYTES)
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UsageError("Use a UTF-8 file.") from None
    if "\0" in value:
        raise UsageError("Variable files cannot contain NUL.")
    return path, {"version": args.version, "value": value}


def revision(value):
    # Both scopes use the same positive SQLite settings clock.
    return type(value) is int and 0 < value < 2**63


def metadata(row):
    return (
        valid_name(row["name"])
        and row["name"] == row["name"].upper()
        and type(row["size"]) is int
        and 1 <= row["size"] <= VALUE_BYTES
        and slug(row["updated_by"])
        and timestamp(row["updated_at"])
    )


def validate(args, data):
    scoped = args.environment is not None
    scope = {"environment", "version"} if scoped else set()
    if scoped and not (
        valid_environment(data["environment"])
        and data["environment"].lower() == args.environment.lower()
        and revision(data["version"])
    ):
        return False
    if args.action == "actions_variable_list":
        rows = data["items"]
        if data.keys() != scope | {"items"} or not isinstance(rows, list):
            return False
        if len(rows) > (100 if scoped else 500):
            return False
        fields = METADATA if scoped else METADATA | {"version"}
        names = set()
        total = 0
        for row in rows:
            if not isinstance(row, dict) or row.keys() != fields or not metadata(row):
                return False
            if not scoped and not revision(row["version"]):
                return False
            names.add(row["name"])
            total += len(row["name"]) + row["size"]
        return len(names) == len(rows) and (not scoped or total <= 256 * 1024)

    if data["name"] != args.name.upper():
        return False
    if args.action == "actions_variable_show":
        value = data["value"]
        return (
            data.keys() == scope | METADATA | {"value", "version"}
            and revision(data["version"])
            and metadata(data)
            and isinstance(value, str)
            and "\0" not in value
            and len(value.encode("utf-8")) == data["size"]
        )
    if args.action == "actions_variable_delete":
        if data.keys() != scope | {"name", "deleted"} or data["deleted"] is not True:
            return False
        if not scoped:
            return True
    elif data.keys() != scope | {"name", "version"}:
        return False
    return revision(data["version"]) and data["version"] > int(args.version)


def warning(args):
    verb = "Delete" if args.action == "actions_variable_delete" else "Set"
    notice = f"{verb} {args.name} in repository {args.id}."
    if args.environment:
        return (
            f"{notice} Environment {args.environment} at version {args.version}."
            " This change invalidates jobs waiting for approval."
        )
    return f"{notice} Expected variable version {args.version}."


def line(row, scoped):
    version = f"  version {row['version']}" if not scoped else ""
    return (
        f"{row['name']}{version}  {row['size']} bytes"
        f"  updated by {row['updated_by']} at {row['updated_at']}"
    )


def human(args, data):
    target = f"Repository {args.id}"
    if args.environment:
        target += f"  environment {data['environment']}  version {data['version']}"
    if args.action == "actions_variable_list":
        rows = [line(row, args.environment) for row in data["items"]]
        return "\n".join([target, *(rows or ["No variables."])])
    if args.action == "actions_variable_show":
        return f"{target}\n{line(data, args.environment)}\nValue {json.dumps(data['value'])}"
    if args.action == "actions_variable_delete":
        receipt = "Deleted."
    else:
        receipt = "Set."
        if not args.environment:
            receipt += f" Variable version {data['version']}."
    return (
        f"{target}\nReceipt for {data['name']}. {receipt} A replay can describe an earlier change."
    )
