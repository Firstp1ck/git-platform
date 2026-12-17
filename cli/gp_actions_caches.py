"""Repository cache metadata and limits from actions/cache_management.py."""

import re
from datetime import datetime, timedelta

from gp_actions_runs import sha256
from gp_response import command, positive, safe, text, timestamp

# Hard upload bound in cache_store. Configured budgets can shrink after a save.
ENTRY_LIMIT = 64 * 1024**2
ENTRY_FIELDS = {
    "id",
    "key",
    "scope",
    "version",
    "size",
    "finalized_at",
    "used_at",
    "expires_at",
    "protected_until",
    "expired",
    "protected",
}
USAGE_FIELDS = {
    "stored_count",
    "stored_bytes",
    "reserved_count",
    "reserved_bytes",
    "entry_limit_bytes",
    "repository_limit_bytes",
    "repository_limit_entries",
    "installation_limit_bytes",
}


def entry(row):
    if not (
        isinstance(row, dict)
        and row.keys() == ENTRY_FIELDS
        and positive(row["id"])
        and text(row["key"], 512, blank=True)
        and row["key"]
        and "," not in row["key"]
        and text(row["scope"], 255)
        and re.fullmatch(
            r"refs/(?:(?:heads|tags)/[^\0]+|pull/[1-9][0-9]{0,18}/merge)", row["scope"]
        )
        and sha256(row["version"])
        and positive(row["size"])
        and row["size"] <= ENTRY_LIMIT
        and type(row["expired"]) is bool
        and type(row["protected"]) is bool
        and not (row["expired"] and row["protected"])
        and all(
            timestamp(row[k]) for k in ("finalized_at", "used_at", "expires_at", "protected_until")
        )
    ):
        return False
    used = datetime.fromisoformat(row["used_at"])
    protected_until = datetime.fromisoformat(row["protected_until"])
    expires = datetime.fromisoformat(row["expires_at"])
    return (
        datetime.fromisoformat(row["finalized_at"]) <= used
        and protected_until - used == timedelta(minutes=10)
        and expires - used == timedelta(days=7)
    )


def usage(data):
    if data.keys() != USAGE_FIELDS or not all(type(v) is int and v >= 0 for v in data.values()):
        return False
    count = data["stored_count"]
    limit = data["entry_limit_bytes"]
    repository = data["repository_limit_bytes"]
    installation = data["installation_limit_bytes"]
    return (
        0 < repository <= 2**40
        and 0 < installation <= 2**42
        and limit == min(ENTRY_LIMIT, repository, installation)
        and count + data["reserved_count"] <= data["repository_limit_entries"] == 512
        and count <= data["stored_bytes"] <= count * ENTRY_LIMIT
        and data["reserved_bytes"] == data["reserved_count"] * limit
    )


def list_block(args, data):
    lines = []
    for row in data["items"]:
        lines.append(
            f"Cache {row['id']}  key {safe(row['key'])}  scope {safe(row['scope'])}  {row['size']} bytes\n"
            f"  Version {row['version']}\n"
            f"  Finalized {row['finalized_at']}  last used {row['used_at']}\n"
            f"  Protected: {'yes' if row['protected'] else 'no'} (until {row['protected_until']})"
            f"  Expired: {'yes' if row['expired'] else 'no'} (expiry {row['expires_at']})"
        )
    if data["next"] is not None:
        lines.append(
            f"Next page: {command(args, 'actions cache list')} {args.id} --before {data['next']}"
        )
    return "\n".join(lines) or "No cache entries."


def usage_block(data):
    return (
        f"Stored entries: {data['stored_count']}, {data['stored_bytes']} bytes\n"
        f"Open reservations: {data['reserved_count']}, {data['reserved_bytes']} bytes\n"
        f"Entry limit: {data['entry_limit_bytes']} bytes\n"
        f"Repository limit: {data['repository_limit_entries']} entries, {data['repository_limit_bytes']} bytes\n"
        f"Installation limit: {data['installation_limit_bytes']} bytes"
    )


def hint(args, status, code):
    if status in (401, 403):
        access = "administrator access" if args.action == "actions_cache_delete" else "membership"
        return f" Check your credentials and current repository {access}."
    if status == 404:
        detail = " Check repository access and the repository ID."
        if args.action == "actions_cache_delete":
            detail += f" Cache {args.cache} may be missing or already removed."
        return detail + " Older servers may lack Actions cache management."
    if code == "actions_cache_in_use":
        return (
            " This entry is protected after recent use. Check protection again with"
            f" {command(args, 'actions cache list')} {args.id} before retrying the same ID."
        )
    if code == "request_id_conflict":
        return (
            " This request ID belongs to another operation. Use it only with the original command."
        )
    return ""
