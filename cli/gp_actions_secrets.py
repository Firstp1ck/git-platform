"""Protected Actions secret entry and metadata-only responses."""

import re
import sys
from datetime import datetime

from gp_actions_variables import VALUE_BYTES, revision, valid_environment, valid_name
from gp_http import Failure
from gp_response import slug, timestamp
from gp_transfer import UsageError, deadline

RETRY = (
    " Keep the same server, account, repository, scope and version."
    " Preserve the exact case of the secret and environment names."
)
ERRORS = {
    "invalid_credentials": "Check your account credentials.",
    "forbidden": "Members can list secrets. Only administrators can change them.",
    "not_found": "Check access, repository, environment and secret name.",
    "invalid_input": "Check the secret name, scope, version and input.",
    "actions_secret_limit": "This scope already holds 100 secrets.",
    "actions_secret_conflict": "Check the secret version with gp actions secret list ID.",
    "actions_environment_conflict": (
        "Check the environment version with gp actions secret list ID --environment ENV."
    ),
    "actions_secrets_unconfigured": "Ask the operator to configure Actions secrets.",
    "actions_secrets_key_file": "Ask the operator to check the Actions secret keys.",
    "request_id_conflict": "The server could not match this request to the original submission.",
    "redirect": "Refused HTTP redirect.",
    "service_unavailable": "The service is unavailable.",
}


def problem(code):
    # Either field in a server error could contain submitted text.
    if code in ERRORS:
        return code, ERRORS[code]
    return "http_error", "The secret request failed."


def endpoint(args, root):
    if args.environment is not None:
        if not valid_environment(args.environment):
            raise UsageError("Use a valid environment name.")
        root += f"/environments/{args.environment}"
    path = root + "/secrets"
    if args.action == "actions_secret_list":
        return path, None
    if not valid_name(args.name):
        raise UsageError(
            "Use up to 128 ASCII letters, digits or underscores. Do not start with a digit or GITHUB_."
        )
    create = args.action == "actions_secret_set" and not args.environment and args.version == "0"
    if not create and not (
        re.fullmatch(r"[1-9][0-9]{0,18}", args.version) and revision(int(args.version))
    ):
        raise UsageError("Use the current version. Only repository creation accepts zero.")
    path += "/" + args.name
    if args.action == "actions_secret_delete":
        path += "/delete"
    return path, {"version": args.version}


def read_value():
    if sys.stdin is None or sys.stdin.isatty():
        raise UsageError("Pipe the secret to --value-stdin.")
    with deadline(15):
        raw = sys.stdin.buffer.read(VALUE_BYTES + 1)
    if not raw or len(raw) > VALUE_BYTES or b"\0" in raw:
        raise UsageError("Pipe 1 to 49152 UTF-8 bytes without NUL.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UsageError("Pipe valid UTF-8 to --value-stdin.") from None


def authorize(args, client, payload):
    if payload is None and not args.account:
        return
    try:
        identity = client.verify()
    except Failure as error:
        if error.status:
            error.code, error.detail = problem(error.code)
        raise
    if payload is None:
        return
    if identity["scope"] != "account":
        raise UsageError("Use an unrestricted account token to change secrets.")
    if identity["user"] != args.confirm_account:
        raise UsageError("The verified username does not match --confirm-account.")
    args.origin = client.origin
    if args.action == "actions_secret_set":
        payload["value"] = read_value()


def metadata(row):
    return (
        isinstance(row, dict)
        and row.keys() == {"name", "version", "created_at", "updated_at", "updated_by"}
        and valid_name(row["name"])
        and row["name"] == row["name"].upper()
        and revision(row["version"])
        and slug(row["updated_by"])
        and timestamp(row["created_at"])
        and timestamp(row["updated_at"])
        and datetime.fromisoformat(row["created_at"]) <= datetime.fromisoformat(row["updated_at"])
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
    if args.action == "actions_secret_list":
        rows = data["items"]
        if data.keys() != scope | {"items"} or not isinstance(rows, list) or len(rows) > 100:
            return False
        names = set()
        for row in rows:
            if not metadata(row) or (scoped and row["version"] > data["version"]):
                return False
            names.add(row["name"])
        return len(names) == len(rows)

    if data["name"] != args.name.upper():
        return False
    if args.action == "actions_secret_delete":
        if data.keys() != scope | {"name", "deleted"} or data["deleted"] is not True:
            return False
        if not scoped:
            return True
    elif data.keys() != scope | {"name", "version"}:
        return False
    return revision(data["version"]) and data["version"] > int(args.version)


def warning(args):
    verb = "Delete" if args.action == "actions_secret_delete" else "Set"
    notice = (
        f"{verb} {args.name} in repository {args.id} on {args.origin} as {args.confirm_account}."
    )
    if args.environment:
        return (
            f"{notice} Environment {args.environment} at version {args.version}."
            " This change invalidates jobs waiting for approval."
        )
    return f"{notice} Expected secret version {args.version}."


def human(args, data):
    target = f"Repository {args.id}"
    if args.environment:
        target += f"  environment {data['environment']}  version {data['version']}"
    if args.action == "actions_secret_list":
        rows = [
            f"{row['name']}  version {row['version']}  created at {row['created_at']}"
            f"  updated by {row['updated_by']} at {row['updated_at']}"
            for row in data["items"]
        ]
        return "\n".join([target, *(rows or ["No secrets."])])
    result = "Deleted." if data.get("deleted") else f"Set at version {data['version']}."
    return (
        f"{target}\nReceipt for {data['name']}. {result} A replay can describe an earlier change."
    )
