"""Actions artifact reads and release promotion, matching actions/promotion.py."""

import re

from gp_actions_runs import JOB_STATUSES, sha256
from gp_response import command, filename, positive, safe, text, timestamp
from gp_transfer import UsageError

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


def promotion_body(args):
    if not filename(args.filename):
        raise UsageError(
            "Use the exact --filename with up to 120 ASCII letters, digits, dots, spaces,"
            " underscores or hyphens. Start with a letter or digit and avoid a final dot or space."
        )
    if not sha256(args.sha256):
        raise UsageError("Use the reviewed --sha256 digest of 64 lowercase hexadecimal digits.")
    return {
        "release_id": str(args.release),
        "filename": args.filename,
        "sha256": args.sha256,
        "visibility": args.visibility,
    }


def promotion_warning(args):
    audience = (
        "Anyone can download it. Public copies may remain after withdrawal."
        if args.visibility == "public"
        else "Making the repository public later exposes this asset."
    )
    return (
        f"Publish Actions artifact {args.file_id} from run {args.run} in repository {args.id}"
        f" to release {args.release} as {args.filename} ({args.visibility})."
        f" SHA-256 {args.sha256}. {audience}"
    )


def promotion_hint(args, status, code):
    artifacts = f"{command(args, 'actions artifact list')} {args.id} {args.run}"
    release = f"{command(args, 'release show')} {args.id} {args.release}"
    if status in (401, 403):
        return " Check your credentials and current writer access."
    if status == 404:
        return (
            f" Check writer access and the IDs with {artifacts} and {release}."
            " Older servers may lack Actions artifact promotion."
        )
    if code == "visibility_changed":
        return (
            f" Check {command(args, 'repo show')} {args.id} before confirming --visibility"
            " with a new request ID."
        )
    if code == "publication_exists":
        return f" Check the existing filename with {command(args, 'release assets')} {args.id} {args.release}."
    if code == "source_mismatch":
        return (
            f" Compare {release} with {command(args, 'actions run show')} {args.id} {args.run}."
            " Choose a release at the tested commit."
        )
    if code in ("artifact_changed", "digest_mismatch"):
        return f" Check the exact filename and SHA-256 with {artifacts}."
    if code in ("artifact_not_promotable", "artifact_name_unsupported") or status == 410:
        return f" Check expiry, release filename and promotion eligibility with {artifacts}."
    if code == "request_id_conflict":
        return " Use the original request ID only with the identical command."
    return ""
