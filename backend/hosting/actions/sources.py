"""Exclusive owner of ActionSourcePin, bounded ref snapshots, diffs, and PR test merges (M3)."""

import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..errors import GIT_LIMIT, Limit, Problem, Unavailable
from ..git import GitFailure, GitTimeout, git
from ..models import ActionAttempt, ActionEvent, ActionSourcePin

logger = logging.getLogger(__name__)

ZERO_OID = "0" * 40
OID_RE = re.compile(r"^[0-9a-f]{40}\Z")
MAX_CAPTURE_REFS = 4096
CAPTURE_TIMEOUT_SECONDS = 3
DIFF_TIMEOUT_SECONDS = 5
MAX_DIFF_FILES = 3000
MAX_DIFF_COMMITS = 1000
MAX_SOURCE_BYTES_PER_REPO = 256 * 1024 * 1024
SOURCE_RETENTION_DAYS = 14
PIN_REF_PREFIX = "refs/git-platform/actions/pins/"


def default_branch_info(repo):
    """Resolve symbolic HEAD to `(branch_ref, commit_oid)` or `('', '')` if missing/unborn."""
    try:
        sym = git("symbolic-ref", "--quiet", "HEAD", repo=repo, timeout=2).decode("utf-8").strip()
    except (GitFailure, GitTimeout, Problem, OSError):
        return "", ""
    if not sym.startswith("refs/heads/"):
        return "", ""
    try:
        oid = git("rev-parse", "--verify", "--quiet", f"{sym}^{{commit}}", repo=repo, timeout=2).decode("ascii").strip()
    except (GitFailure, GitTimeout, Problem, OSError):
        return sym, ""
    return (sym, oid) if OID_RE.fullmatch(oid) else (sym, "")


def capture_refs(repo):
    """Capture bounded branch and tag ref map `{refname: {oid, objecttype, peeled}}` outside SQL.

    Raises `Problem` / `Unavailable` / `Limit` if capture cannot be guaranteed.
    """
    raw = git(
        "for-each-ref",
        "--sort=refname",
        "--format=%(objectname)%00%(objecttype)%00%(*objectname)%00%(*objecttype)%00%(refname)",
        "refs/heads/",
        "refs/tags/",
        repo=repo,
        timeout=CAPTURE_TIMEOUT_SECONDS,
        limit=GIT_LIMIT,
    )
    refs = {}
    lines = [line for line in raw.splitlines() if line]
    if len(lines) > MAX_CAPTURE_REFS:
        raise Limit()
    for line in lines:
        parts = line.decode("utf-8", errors="surrogateescape").split("\x00")
        if len(parts) != 5:
            continue
        oid, obj_type, peeled_oid, peeled_type, refname = parts
        if not OID_RE.fullmatch(oid):
            continue
        if obj_type == "commit":
            commit = oid
        elif obj_type == "tag" and peeled_type == "commit" and OID_RE.fullmatch(peeled_oid):
            commit = peeled_oid
        else:
            commit = ""
        refs[refname] = {
            "oid": oid,
            "objecttype": obj_type,
            "peeled": commit,
            "peeled_type": peeled_type or obj_type,
        }
    return refs


def _is_ancestor(repo, old_commit, new_commit):
    if not (OID_RE.fullmatch(old_commit) and OID_RE.fullmatch(new_commit)):
        return False
    try:
        git("merge-base", "--is-ancestor", old_commit, new_commit, repo=repo, timeout=2)
        return True
    except GitFailure:
        return False
    except (GitTimeout, Problem, OSError):
        return False


def classify_ref_changes(repo, before_map, after_map):
    """Compare exact pre- and post-receive ref maps into ordered per-ref change descriptors."""
    before_map = before_map or {}
    after_map = after_map or {}
    changes = []
    all_refs = sorted(set(before_map) | set(after_map))
    for refname in all_refs:
        old = before_map.get(refname)
        new = after_map.get(refname)
        if old == new:
            continue
        is_tag = refname.startswith("refs/tags/")
        ref_type = "tag" if is_tag else "branch"
        if old is None and new is not None:
            changes.append(
                {
                    "ref": refname,
                    "ref_type": ref_type,
                    "kind": "created",
                    "before_oid": ZERO_OID,
                    "after_oid": new["oid"],
                    "peeled_commit": new["peeled"],
                    "objecttype": new["objecttype"],
                    "forced": False,
                    "non_commit": not bool(new["peeled"]),
                }
            )
        elif old is not None and new is None:
            changes.append(
                {
                    "ref": refname,
                    "ref_type": ref_type,
                    "kind": "deleted",
                    "before_oid": old["oid"],
                    "after_oid": ZERO_OID,
                    "peeled_commit": "",
                    "objecttype": old["objecttype"],
                    "forced": False,
                    "non_commit": False,
                }
            )
        else:
            assert old is not None and new is not None
            old_commit = old.get("peeled") or ""
            new_commit = new.get("peeled") or ""
            forced = False
            if old_commit and new_commit and old_commit != new_commit:
                forced = not _is_ancestor(repo, old_commit, new_commit)
            elif old["oid"] != new["oid"] and is_tag:
                forced = True
            changes.append(
                {
                    "ref": refname,
                    "ref_type": ref_type,
                    "kind": "updated",
                    "before_oid": old["oid"],
                    "after_oid": new["oid"],
                    "peeled_commit": new_commit,
                    "objecttype": new["objecttype"],
                    "forced": forced,
                    "non_commit": not bool(new_commit),
                }
            )
    return changes


def diff_changed_files(repo, *, mode, before_oid="", after_oid="", base_oid="", head_oid="", default_oid=""):
    """Compute bounded changed-file paths distinguishing run-on-timeout from unavailable source.

    Modes:
    - `"push_two_dot"`: `before_oid..after_oid` (for updated branches)
    - `"new_branch"`: compares against parent of deepest pushed ancestor not in `default_oid`
    - `"pr_three_dot"`: `base_oid...head_oid` (three-dot merge-base diff for pull requests)

    Returns `{files, truncated, run_on_timeout, unavailable, reason, commit_count}`.
    """
    result = {
        "files": [],
        "truncated": False,
        "run_on_timeout": False,
        "unavailable": False,
        "reason": "",
        "commit_count": 0,
    }
    try:
        if mode == "pr_three_dot":
            if not (OID_RE.fullmatch(base_oid) and OID_RE.fullmatch(head_oid)):
                result.update(unavailable=True, reason="missing_pr_oids")
                return result
            rev_range = f"{base_oid}...{head_oid}"
            # Verify both commits exist
            for oid in (base_oid, head_oid):
                git("cat-file", "-e", f"{oid}^{{commit}}", repo=repo, timeout=2)
            commits_raw = git(
                "rev-list", f"--max-count={MAX_DIFF_COMMITS + 1}", f"{base_oid}..{head_oid}",
                repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
            )
            commits = [c for c in commits_raw.splitlines() if c]
            result["commit_count"] = len(commits)
            if len(commits) > MAX_DIFF_COMMITS:
                result.update(truncated=True, run_on_timeout=True, reason="commit_limit_exceeded")
                return result
            diff_raw = git(
                "diff", "--name-only", "-z", rev_range,
                repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
            )
        elif mode == "push_two_dot":
            if not (OID_RE.fullmatch(before_oid) and OID_RE.fullmatch(after_oid)):
                result.update(unavailable=True, reason="missing_push_oids")
                return result
            if before_oid == after_oid:
                return result
            for oid in (before_oid, after_oid):
                git("cat-file", "-e", f"{oid}^{{commit}}", repo=repo, timeout=2)
            commits_raw = git(
                "rev-list", f"--max-count={MAX_DIFF_COMMITS + 1}", f"{before_oid}..{after_oid}",
                repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
            )
            commits = [c for c in commits_raw.splitlines() if c]
            result["commit_count"] = len(commits)
            if len(commits) > MAX_DIFF_COMMITS:
                result.update(truncated=True, run_on_timeout=True, reason="commit_limit_exceeded")
                return result
            diff_raw = git(
                "diff", "--name-only", "-z", f"{before_oid}..{after_oid}",
                repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
            )
        elif mode == "new_branch":
            if not OID_RE.fullmatch(after_oid):
                result.update(unavailable=True, reason="missing_new_branch_oid")
                return result
            git("cat-file", "-e", f"{after_oid}^{{commit}}", repo=repo, timeout=2)
            base_ref = ""
            if default_oid and OID_RE.fullmatch(default_oid) and default_oid != after_oid:
                try:
                    mb = git("merge-base", default_oid, after_oid, repo=repo, timeout=2).decode("ascii").strip()
                    if OID_RE.fullmatch(mb):
                        base_ref = mb
                except GitFailure:
                    base_ref = ""
            if base_ref:
                commits_raw = git(
                    "rev-list", f"--max-count={MAX_DIFF_COMMITS + 1}", f"{base_ref}..{after_oid}",
                    repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
                )
                commits = [c for c in commits_raw.splitlines() if c]
                result["commit_count"] = len(commits)
                if len(commits) > MAX_DIFF_COMMITS:
                    result.update(truncated=True, run_on_timeout=True, reason="commit_limit_exceeded")
                    return result
                if commits:
                    deepest = commits[-1].decode("ascii")
                    try:
                        parent = git("rev-parse", "--verify", "--quiet", f"{deepest}^", repo=repo, timeout=2).decode("ascii").strip()
                    except GitFailure:
                        parent = ""
                    diff_target = f"{parent}..{after_oid}" if OID_RE.fullmatch(parent) else f"{base_ref}..{after_oid}"
                    diff_raw = git(
                        "diff", "--name-only", "-z", diff_target,
                        repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
                    )
                else:
                    return result
            else:
                # Root/orphan branch: diff against empty tree via diff-tree --root
                commits_raw = git(
                    "rev-list", f"--max-count={MAX_DIFF_COMMITS + 1}", after_oid,
                    repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
                )
                commits = [c for c in commits_raw.splitlines() if c]
                result["commit_count"] = len(commits)
                if len(commits) > MAX_DIFF_COMMITS:
                    result.update(truncated=True, run_on_timeout=True, reason="commit_limit_exceeded")
                    return result
                empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
                diff_raw = git(
                    "diff", "--name-only", "-z", empty_tree, after_oid,
                    repo=repo, timeout=DIFF_TIMEOUT_SECONDS, limit=GIT_LIMIT,
                )
        else:
            result.update(unavailable=True, reason=f"unknown_diff_mode:{mode}")
            return result
    except (GitTimeout, Limit):
        result.update(truncated=True, run_on_timeout=True, reason="diff_timeout_or_size_limit")
        return result
    except (GitFailure, Problem, OSError):
        result.update(unavailable=True, reason="source_object_unavailable")
        return result

    paths = [p.decode("utf-8", errors="surrogateescape") for p in diff_raw.split(b"\x00") if p]
    if len(paths) > MAX_DIFF_FILES:
        # Per GitHub diff limits: evaluate path filters against the first 3,000 files
        # rather than bypassing path filters unconditionally.
        result["files"] = paths[:MAX_DIFF_FILES]
        result["truncated"] = True
        result["run_on_timeout"] = False
        result["reason"] = "file_limit_exceeded"
    else:
        result["files"] = paths
    return result


def build_test_merge(repo, base_oid, head_oid):
    """Build an isolated PR test merge commit `M` with parents `(base_oid, head_oid)` outside SQL.

    Uses `git merge-tree --write-tree` + `git commit-tree` with no worktree
    mutations. Returns `{"ok": True, "merge_oid": ..., "tree_oid": ...}` or
    `{"ok": False, "conflict": True/False, "reason": ...}`.
    """
    if not (OID_RE.fullmatch(base_oid) and OID_RE.fullmatch(head_oid)):
        return {"ok": False, "conflict": False, "reason": "invalid_oids"}
    try:
        mt = git("merge-tree", "--write-tree", base_oid, head_oid, repo=repo, timeout=DIFF_TIMEOUT_SECONDS)
    except GitFailure:
        return {"ok": False, "conflict": True, "reason": "merge_conflict"}
    except (GitTimeout, Problem, OSError) as err:
        return {"ok": False, "conflict": False, "reason": f"merge_unavailable:{err}"}

    first_line = (mt.splitlines()[0].decode("ascii", errors="ignore").strip() if mt else "")
    if not OID_RE.fullmatch(first_line):
        return {"ok": False, "conflict": True, "reason": "merge_tree_unexpected_output"}

    tree_oid = first_line
    env = {
        "GIT_AUTHOR_NAME": "Git Platform Actions",
        "GIT_AUTHOR_EMAIL": "actions@git-platform.local",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "Git Platform Actions",
        "GIT_COMMITTER_EMAIL": "actions@git-platform.local",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    try:
        merge_oid = (
            git(
                "commit-tree",
                tree_oid,
                "-p",
                base_oid,
                "-p",
                head_oid,
                "-m",
                f"Test merge {head_oid[:12]} into {base_oid[:12]}",
                repo=repo,
                env=env,
                timeout=3,
            )
            .decode("ascii")
            .strip()
        )
    except (GitFailure, GitTimeout, Problem, OSError):
        return {"ok": False, "conflict": False, "reason": "commit_tree_failed"}
    if not OID_RE.fullmatch(merge_oid):
        return {"ok": False, "conflict": False, "reason": "invalid_merge_oid"}
    return {"ok": True, "conflict": False, "merge_oid": merge_oid, "tree_oid": tree_oid}


def _rev_list_objects(repo, *args):
    return [
        line.strip()
        for line in git(
            "rev-list", "--objects", "--no-object-names", *args, repo=repo, timeout=10, limit=GIT_LIMIT
        )
        .decode("ascii")
        .splitlines()
        if line.strip()
    ]


def _measure_pin_retention(repo, tips):
    """Return `(pin_bytes, total_bytes)` of logical object bytes that pins retain beyond ordinary refs.

    `pin_bytes` covers every object reachable from `tips` (full history, not only the tip tree) that no
    non-pin ref reaches. `total_bytes` adds every object that existing pins retain the same way, so the
    quota bounds what Actions keeps alive after branches are rewritten or deleted. Raises `Unavailable`
    when Git cannot measure, so an unmeasured pin is never installed.
    """
    live = ("--not", f"--exclude={PIN_REF_PREFIX}*", "--all")
    try:
        own = set(_rev_list_objects(repo, *tips, *live))
        retained = _rev_list_objects(repo, *tips, f"--glob={PIN_REF_PREFIX}*", *live)
        sizes = {}
        if retained:
            out = git(
                "cat-file",
                "--batch-check=%(objectname) %(objectsize)",
                body=("\n".join(retained) + "\n").encode("ascii"),
                repo=repo,
                timeout=10,
                limit=GIT_LIMIT,
            )
            for line in out.decode("ascii").splitlines():
                oid, _, size = line.partition(" ")
                sizes[oid] = int(size)
    except (GitFailure, GitTimeout, Problem, OSError, ValueError, UnicodeDecodeError) as err:
        raise Unavailable("Actions source retention") from err
    if any(oid not in sizes for oid in retained):
        raise Unavailable("Actions source retention")
    return sum(sizes[oid] for oid in own if oid in sizes), sum(sizes.values())


def pin_source_commit(
    repo, *, event, ref, commit_oid, base_oid="", head_oid="", tree_oid="", tag_oid=""
):
    """Retain `commit_oid` (and optional annotated `tag_oid`) privately under `refs/git-platform/actions/pins/<id>`.

    Caller should hold the repository lock when mutating refs. Returns the
    created `ActionSourcePin` or raises `Problem`/`Limit`/`Unavailable`.
    """
    if not OID_RE.fullmatch(commit_oid):
        raise Problem(400, "actions_invalid_source_commit", "Source pin requires a 40-hex commit OID.")
    if tag_oid and not OID_RE.fullmatch(tag_oid):
        tag_oid = ""
    if not tree_oid:
        try:
            tree_oid = git("rev-parse", "--verify", f"{commit_oid}^{{tree}}", repo=repo, timeout=2).decode("ascii").strip()
        except (GitFailure, GitTimeout, Problem, OSError):
            tree_oid = ""
    tips = [commit_oid] + ([tag_oid] if tag_oid and tag_oid != commit_oid else [])
    byte_est, retained_total = _measure_pin_retention(repo, tips)
    if retained_total > MAX_SOURCE_BYTES_PER_REPO:
        raise Limit()

    expires = timezone.now() + timedelta(days=SOURCE_RETENTION_DAYS)
    with transaction.atomic():
        pin = ActionSourcePin.objects.create(
            repo=repo,
            event=event,
            ref=ref,
            commit_oid=commit_oid,
            base_oid=base_oid,
            head_oid=head_oid,
            tree_oid=tree_oid if OID_RE.fullmatch(tree_oid) else "",
            byte_length=byte_est,
            expires_at=expires,
            purged=False,
        )
        pin_ref = f"{PIN_REF_PREFIX}{pin.pk}"
        pin.pin_ref = pin_ref
        pin.save(update_fields=["pin_ref"])

    try:
        git("update-ref", pin_ref, commit_oid, repo=repo, timeout=3)
        if tag_oid and tag_oid != commit_oid:
            git("update-ref", f"{pin_ref}-tag", tag_oid, repo=repo, timeout=3)
    except (GitFailure, GitTimeout, Problem, OSError) as err:
        logger.warning("Failed to install private Actions source pin %s: %s", pin_ref, err)
        ActionSourcePin.objects.filter(pk=pin.pk).update(purged=True, pin_ref="")
        raise Unavailable("Actions source retention") from err
    return pin


def _ref_target(repo, ref):
    try:
        out = git("rev-parse", "--verify", "--quiet", ref, repo=repo, timeout=2, missing_ok=True)
    except (GitFailure, GitTimeout, Problem, OSError):
        return ""
    oid = (out or b"").decode("ascii", "replace").strip()
    return oid if OID_RE.fullmatch(oid) else ""


def ensure_pin_refs(repo, pin, *, tag_oid=""):
    """Verify that `pin`'s private refs point at its commit (and `tag_oid`), repairing them when absent.

    A pin row is committed before its refs are written, so a crash between the two leaves a row without
    a ref. Recovery must not trust the row alone. Marks the pin purged and raises `Unavailable` when the
    objects are gone or the refs cannot be written.
    """
    if not pin.pin_ref:
        raise Unavailable("Actions source retention")
    wanted = [(pin.pin_ref, pin.commit_oid)]
    if tag_oid and OID_RE.fullmatch(tag_oid) and tag_oid != pin.commit_oid:
        wanted.append((f"{pin.pin_ref}-tag", tag_oid))
    try:
        for ref, oid in wanted:
            if _ref_target(repo, ref) != oid:
                git("update-ref", ref, oid, repo=repo, timeout=3)
    except (GitFailure, GitTimeout, Problem, OSError) as err:
        logger.warning("Failed to repair private Actions source pin %s: %s", pin.pin_ref, err)
        ActionSourcePin.objects.filter(pk=pin.pk).update(purged=True)
        raise Unavailable("Actions source retention") from err
    return pin


def has_pinned_source(repo, commit_oid):
    """Return True if a verified pin ref or a live Git object exists for `commit_oid`."""
    if not OID_RE.fullmatch(commit_oid or ""):
        return False
    for pin in ActionSourcePin.objects.filter(repo=repo, commit_oid=commit_oid, purged=False).exclude(pin_ref=""):
        if _ref_target(repo, pin.pin_ref) == commit_oid:
            return True
    try:
        git("cat-file", "-e", f"{commit_oid}^{{commit}}", repo=repo, timeout=2)
        return True
    except (GitFailure, GitTimeout, Problem, OSError):
        return False


def expire_pins(*, repo=None, limit=32):
    """Expire and remove private pin refs ONLY after expiry AND once all consuming attempts finish."""
    now = timezone.now()
    qs = ActionSourcePin.objects.select_related("repo").filter(
        purged=False, expires_at__isnull=False, expires_at__lte=now
    )
    if repo is not None:
        qs = qs.filter(repo=repo)

    purged = 0
    for pin in qs.order_by("expires_at")[: max(1, min(int(limit), 32))]:
        # Keep pin alive while any pending event consumer or active/waiting attempt references it.
        event_pending = (
            pin.event_id is not None
            and ActionEvent.objects.filter(pk=pin.event_id, status="pending").exists()
        ) or ActionEvent.objects.filter(
            repo=pin.repo,
            status="pending",
        ).filter(
            Q(peeled_commit=pin.commit_oid)
            | Q(after_oid=pin.commit_oid)
            | Q(head_oid=pin.commit_oid)
            | Q(before_oid=pin.commit_oid)
            | Q(base_oid=pin.commit_oid)
            | Q(payload__default_oid=pin.commit_oid)
        ).exists()
        if event_pending:
            continue
        in_use = ActionAttempt.objects.filter(
            repo=pin.repo,
            run__source_commit=pin.commit_oid,
            status__in=("pending", "waiting", "leased", "running", "cleaning", "cancelling", "recovery_required"),
        ).exists()
        if in_use:
            continue
        if pin.pin_ref:
            for ref_to_del in (pin.pin_ref, f"{pin.pin_ref}-tag"):
                try:
                    git("update-ref", "-d", ref_to_del, repo=pin.repo, timeout=2)
                except (GitFailure, GitTimeout, Problem, OSError):
                    pass
        ActionSourcePin.objects.filter(pk=pin.pk, purged=False).update(purged=True)
        purged += 1
    return purged
