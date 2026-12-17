"""Member reads of Actions artifacts, ordered as in actions/promotion.py."""

import re

from gp_actions_runs import JOB_STATUSES, sha256
from gp_response import command, filename, positive, safe, text, timestamp

FIELDS = {
    "id",
    "name",
    "size",
    "sha256",
    "attempt_number",
    "job",
    "job_status",
    "expires_at",
    "expired",
    "promotable",
}
# Match artifact_store._check_name and FILE_LIMIT, including names unsuitable for releases.
FORBIDDEN = re.compile(r'["*/:<>?\\|\x00-\x1f\x7f]')
FILE_LIMIT = 8 * 1024**2


def artifact(row):
    return (
        isinstance(row, dict)
        and row.keys() == FIELDS
        and positive(row["id"])
        and text(row["name"], 120)
        and row["name"] == row["name"].strip()
        and not FORBIDDEN.search(row["name"])
        and type(row["size"]) is int
        and 1 <= row["size"] <= FILE_LIMIT
        and sha256(row["sha256"])
        and positive(row["attempt_number"])
        and text(row["job"], 128)
        and row["job_status"] in JOB_STATUSES
        and timestamp(row["expires_at"])
        and type(row["expired"]) is bool
        and type(row["promotable"]) is bool
        and (
            not row["promotable"]
            or (not row["expired"] and row["job_status"] == "succeeded" and filename(row["name"]))
        )
    )


def listing(data):
    if data.keys() != {"items"} or not isinstance(data["items"], list):
        return False
    seen = set()
    previous = None
    for row in data["items"]:
        if not artifact(row) or row["id"] in seen:
            return False
        current = row["attempt_number"], row["id"]
        if previous is not None and current >= previous:
            return False
        seen.add(row["id"])
        previous = current
    return True


def summary(row):
    expiry = "expired" if row["expired"] else "expires"
    promotion = "yes" if row["promotable"] else "no"
    return (
        f"Artifact {row['id']}  {safe(row['name'])}  attempt {row['attempt_number']}"
        f"  job {safe(row['job'])} ({row['job_status']})  {row['size']} bytes\n"
        f"  SHA-256 {row['sha256']}  {expiry} {row['expires_at']}  promotable {promotion}"
    )


def hint(args, status):
    if status in (401, 403):
        return " Check your credentials and current repository membership."
    if status == 404:
        return (
            " Check the run and artifact IDs and repository access."
            " Older servers may lack Actions artifact support or downloads."
        )
    if status in (409, 410):
        return (
            " Check the latest attempt and expiry with"
            f" {command(args, 'actions artifact list')} {args.id} {args.run}."
        )
    if status == 503:
        return (
            " Try again later. If the problem persists, ask the operator to check artifact storage."
        )
    return ""
