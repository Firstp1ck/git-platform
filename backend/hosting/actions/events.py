"""Exclusive owner of ActionPendingReceive, ActionEvent, ActionEventCursor, and cron schedules (M3).

Captures bounded pre/post-receive Git ref diffs and SQL-native lifecycle events
inside their originating transactions, enforces ordered GitHub Actions glob and
path filters, evaluates five-field IANA cron schedules with minimum 5-minute
intervals and downtime coalescing, and processes pending events fairly within
bounded 32-operation / 30-second batches.
"""

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..access import authorized, forbidden
from ..errors import Limit, Problem, Unavailable, invalid
from ..models import (
    ActionAttempt,
    ActionEvent,
    ActionEventCursor,
    ActionForkApproval,
    ActionPendingReceive,
    ActionPolicy,
    ActionRun,
    ActionScheduleEntry,
    ActionScheduleRun,
    MergeCandidate,
    Pull,
    Repository,
)
from ..publication import locked
from . import sources

logger = logging.getLogger(__name__)

MAX_EVENT_OPS = 32
MAX_EVENT_SECONDS = 30.0
MAX_PAYLOAD_BYTES = 64 * 1024
MIN_CRON_INTERVAL_MINUTES = 5

MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
DOW_NAMES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}

DEFAULT_PR_TYPES = ("opened", "synchronize", "reopened")


def repo_has_actions_capture(repo):
    """Return True when the repository has at least one enabled owner-approved Actions policy."""
    return ActionPolicy.objects.filter(repo=repo, enabled=True).exists()


def _bounded_payload(payload):
    data = payload if isinstance(payload, dict) else {}
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    if len(raw) <= MAX_PAYLOAD_BYTES:
        return data
    return {"truncated": True, "original_bytes": len(raw)}


# ---------------------------------------------------------------------------
# Ordered positive / negative GitHub Actions glob matcher
# ---------------------------------------------------------------------------

def _glob_to_regex(pattern):
    """Compile a single positive GitHub Actions glob pattern (`*`, `**`, `?`, `+`, `[...]`) to regex.

    Per GitHub filter pattern syntax:
    - `*` matches zero or more non-`/` characters
    - `**` matches zero or more characters including `/`
    - `?` matches zero or one of the preceding character/atom
    - `+` matches one or more of the preceding character/atom
    - `[...]` matches a character class
    """
    i = 0
    n = len(pattern)
    out = ["^"]
    has_atom = False
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
            has_atom = False
        elif ch in ("?", "+"):
            if has_atom:
                out.append(ch)
                has_atom = False
            else:
                out.append(re.escape(ch))
                has_atom = True
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                inner = pattern[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = j + 1
            has_atom = True
        else:
            out.append(re.escape(ch))
            has_atom = True
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def match_ordered_globs(value, patterns, *, ignore_mode=False):
    """Evaluate ordered positive and `!`-negated GitHub Actions globs.

    - In positive mode (`branches`, `tags`, `paths`): starts unmatched; each
      matching positive pattern sets matched=True and each matching `!` pattern
      sets matched=False (last matching rule wins).
    - In ignore mode (`branches-ignore`, `tags-ignore`, `paths-ignore`): starts
      not-ignored; each matching positive pattern sets ignored=True and each
      matching `!` pattern sets ignored=False; returns `not ignored`.
    """
    if not patterns:
        return True
    state = False
    for raw in patterns:
        if not isinstance(raw, str) or not raw:
            continue
        negated = raw.startswith("!")
        pat = raw[1:] if negated else raw
        if not pat:
            continue
        if _glob_to_regex(pat).match(value):
            state = not negated
    return (not state) if ignore_mode else state


def match_path_globs(changed_files, patterns, *, ignore_mode=False):
    """Return True if at least one changed file passes ordered path filters."""
    if not patterns:
        return True
    if not changed_files:
        return False
    return any(match_ordered_globs(path, patterns, ignore_mode=ignore_mode) for path in changed_files)


def evaluate_trigger_filters(event_name, action, ref, changed_files, cfg, *, diff_info=None):
    """Evaluate ref, branch/tag separation, activity type, and path filters.

    Returns `(matched: bool, reason: str)`.
    """
    cfg = cfg or {}
    if event_name == "pull_request_target":
        return False, "held_until_m8"

    # Activity type filtering
    allowed_types = cfg.get("types")
    if event_name == "pull_request":
        effective_types = allowed_types if allowed_types else list(DEFAULT_PR_TYPES)
        if action and action not in effective_types:
            return False, f"activity_type_filtered:{action}"
    elif allowed_types:
        if action not in allowed_types:
            return False, f"activity_type_filtered:{action}"

    if event_name == "push":
        is_tag = ref.startswith("refs/tags/")
        is_branch = ref.startswith("refs/heads/")
        has_branch_filter = bool(cfg.get("branches") or cfg.get("branches_ignore"))
        has_tag_filter = bool(cfg.get("tags") or cfg.get("tags_ignore"))

        if is_branch:
            if has_tag_filter and not has_branch_filter:
                return False, "branch_excluded_by_tag_only_filter"
            branch_name = ref.removeprefix("refs/heads/")
            if cfg.get("branches") and not match_ordered_globs(branch_name, cfg["branches"]):
                return False, f"branch_filtered:{branch_name}"
            if cfg.get("branches_ignore") and not match_ordered_globs(
                branch_name, cfg["branches_ignore"], ignore_mode=True
            ):
                return False, f"branch_ignored:{branch_name}"
        elif is_tag:
            if has_branch_filter and not has_tag_filter:
                return False, "tag_excluded_by_branch_only_filter"
            tag_name = ref.removeprefix("refs/tags/")
            if cfg.get("tags") and not match_ordered_globs(tag_name, cfg["tags"]):
                return False, f"tag_filtered:{tag_name}"
            if cfg.get("tags_ignore") and not match_ordered_globs(
                tag_name, cfg["tags_ignore"], ignore_mode=True
            ):
                return False, f"tag_ignored:{tag_name}"
            # GitHub Actions: no path filtering for tag pushes!
            return True, "matched_tag_push"

    elif event_name == "pull_request":
        base_branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
        if cfg.get("branches") and not match_ordered_globs(base_branch, cfg["branches"]):
            return False, f"pr_base_filtered:{base_branch}"
        if cfg.get("branches_ignore") and not match_ordered_globs(
            base_branch, cfg["branches_ignore"], ignore_mode=True
        ):
            return False, f"pr_base_ignored:{base_branch}"

    elif event_name == "merge_group":
        # GitHub filters a merge group by the branch it merges into, not by its own queue ref.
        base_ref = str((diff_info or {}).get("base_ref") or "")
        base_branch = base_ref.removeprefix("refs/heads/")
        if cfg.get("branches") and not match_ordered_globs(base_branch, cfg["branches"]):
            return False, f"merge_group_base_filtered:{base_branch}"
        if cfg.get("branches_ignore") and not match_ordered_globs(
            base_branch, cfg["branches_ignore"], ignore_mode=True
        ):
            return False, f"merge_group_base_ignored:{base_branch}"

    elif event_name == "workflow_run":
        wf_list = cfg.get("workflows")
        if wf_list:
            wf_candidates = set()
            if diff_info and isinstance(diff_info.get("workflow_candidates"), (list, tuple, set)):
                wf_candidates.update(str(x) for x in diff_info["workflow_candidates"] if x)
            if not any(w in wf_candidates for w in wf_list):
                return False, "workflow_run_name_filtered"
        branch_name = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
        if cfg.get("branches") and not match_ordered_globs(branch_name, cfg["branches"]):
            return False, f"workflow_run_branch_filtered:{branch_name}"
        if cfg.get("branches_ignore") and not match_ordered_globs(
            branch_name, cfg["branches_ignore"], ignore_mode=True
        ):
            return False, f"workflow_run_branch_ignored:{branch_name}"

    # Path filters (for branch pushes and pull_request)
    has_paths = bool(cfg.get("paths") or cfg.get("paths_ignore"))
    if has_paths and event_name in ("push", "pull_request"):
        di = diff_info or {}
        if di.get("unavailable"):
            return False, f"source_unavailable:{di.get('reason') or 'diff_failed'}"
        if di.get("run_on_timeout"):
            return True, f"matched_run_on_timeout:{di.get('reason') or 'truncated'}"
        if cfg.get("paths") and not match_path_globs(changed_files, cfg["paths"]):
            return False, "paths_filtered"
        if cfg.get("paths_ignore") and not match_path_globs(
            changed_files, cfg["paths_ignore"], ignore_mode=True
        ):
            return False, "paths_ignored"

    return True, "matched"


# ---------------------------------------------------------------------------
# Five-field cron parser & IANA timezone scheduler (min 5-minute interval)
# ---------------------------------------------------------------------------

def _parse_cron_field(token, low, high, *, names=None, is_dow=False):
    values = set()
    for part in token.split(","):
        part = part.strip()
        if not part:
            raise invalid("Empty cron field segment.")
        step = 1
        if "/" in part:
            base, _, step_str = part.partition("/")
            if not step_str.isdigit() or int(step_str) <= 0:
                raise invalid(f"Invalid cron step {part!r}.")
            step = int(step_str)
        else:
            base = part

        def _val(s):
            up = s.upper()
            if names and up in names:
                return names[up]
            if not s.isdigit():
                raise invalid(f"Invalid cron value {s!r}.")
            v = int(s)
            if is_dow and v == 7:
                return 0
            if not (low <= v <= high):
                raise invalid(f"Cron value {v} out of range {low}..{high}.")
            return v

        if base == "*":
            start, end = low, high
        elif "-" in base:
            a, _, b = base.partition("-")
            start, end = _val(a), _val(b)
            if is_dow and b == "7":
                end = 7
            if start > end:
                raise invalid(f"Invalid cron range {base!r}.")
        else:
            v = _val(base)
            start, end = v, (high if "/" in part else v)

        for n in range(start, end + 1, step):
            values.add(0 if (is_dow and n == 7) else n)
    if not values:
        raise invalid("Cron field matched no values.")
    return frozenset(values)


def parse_cron(expr, *, timezone_name="UTC"):
    """Parse and validate a 5-field cron expression enforcing >= 5-minute minimum interval."""
    if not isinstance(expr, str):
        raise invalid("Cron expression must be a string.")
    fields = expr.strip().split()
    if len(fields) != 5:
        raise invalid("Cron expression must have exactly five fields (minute hour dom month dow).")

    try:
        tz = ZoneInfo(timezone_name or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise invalid(f"Unsupported IANA timezone {timezone_name!r}.") from exc

    minutes = _parse_cron_field(fields[0], 0, 59)
    hours = _parse_cron_field(fields[1], 0, 23)
    doms = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12, names=MONTH_NAMES)
    dows = _parse_cron_field(fields[4], 0, 7, names=DOW_NAMES, is_dow=True)

    # Enforce minimum 5-minute interval between any two scheduled minutes across adjacent hours.
    sorted_m = sorted(minutes)
    for i in range(1, len(sorted_m)):
        if sorted_m[i] - sorted_m[i - 1] < MIN_CRON_INTERVAL_MINUTES:
            raise invalid("Schedule cron expressions must have at least a 5-minute interval.")
    if len(sorted_m) >= 1 and any(((h + 1) % 24) in hours for h in hours):
        wrap_gap = (60 - sorted_m[-1]) + sorted_m[0]
        if wrap_gap < MIN_CRON_INTERVAL_MINUTES:
            raise invalid("Schedule cron expressions must have at least a 5-minute interval.")

    return {
        "expr": " ".join(fields),
        "tz": tz,
        "timezone_name": timezone_name or "UTC",
        "minutes": minutes,
        "hours": hours,
        "doms": doms,
        "months": months,
        "dows": dows,
        "dom_star": fields[2] == "*",
        "dow_star": fields[4] == "*",
    }


def _cron_matches_local(spec, dt_local):
    if dt_local.month not in spec["months"]:
        return False
    # Standard cron: weekday 0=Sunday..6=Saturday (Python weekday(): Mon=0..Sun=6)
    cron_dow = (dt_local.weekday() + 1) % 7
    dom_ok = dt_local.day in spec["doms"]
    dow_ok = cron_dow in spec["dows"]
    if not spec["dom_star"] and not spec["dow_star"]:
        day_ok = dom_ok or dow_ok
    else:
        day_ok = dom_ok and dow_ok
    if not day_ok:
        return False
    return dt_local.hour in spec["hours"] and dt_local.minute in spec["minutes"]


def next_cron_utc(spec, after_utc):
    """Return the earliest UTC datetime strictly after `after_utc` matching `spec`.

    Walks UTC monotonically so:
    - Spring-forward DST gaps advance any skipped local occurrence to the first
      valid instant immediately after the gap (matching GitHub / IANA cron semantics).
    - Autumn repeated local times (`fold == 1`) fire only once at `fold == 0`.
    """
    if after_utc.tzinfo is None:
        after_utc = after_utc.replace(tzinfo=dt_timezone.utc)
    else:
        after_utc = after_utc.astimezone(dt_timezone.utc)
    cur = after_utc.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = cur + timedelta(days=366 * 4)
    tz = spec["tz"]
    prev_local = (cur - timedelta(minutes=1)).astimezone(tz)

    while cur < limit:
        local = cur.astimezone(tz)
        # Detect DST spring-forward jump between `prev_local` and `local`:
        # if local clocks jumped forward by > 1 minute, check every skipped wall minute!
        prev_off = prev_local.utcoffset() or timedelta(0)
        cur_off = local.utcoffset() or timedelta(0)
        if cur_off > prev_off:
            gap_start = prev_local.replace(tzinfo=None) + timedelta(minutes=1)
            gap_end = local.replace(tzinfo=None)
            probe = gap_start
            while probe < gap_end:
                if _cron_matches_local(spec, probe):
                    return cur
                probe += timedelta(minutes=1)

        if local.fold == 1:
            # Skip repeated local wall time during autumn fallback transition.
            prev_local = local
            cur += timedelta(minutes=1)
            continue

        if local.month not in spec["months"]:
            if local.day < 28:
                cur += timedelta(hours=12)
            elif local.hour < 23:
                cur += timedelta(hours=1)
            else:
                cur += timedelta(minutes=1)
            prev_local = (cur - timedelta(minutes=1)).astimezone(tz)
            continue

        cron_dow = (local.weekday() + 1) % 7
        dom_ok = local.day in spec["doms"]
        dow_ok = cron_dow in spec["dows"]
        day_ok = (dom_ok or dow_ok) if (not spec["dom_star"] and not spec["dow_star"]) else (dom_ok and dow_ok)
        if not day_ok:
            if local.hour < 22:
                cur += timedelta(hours=1)
            elif local.hour < 23:
                cur += timedelta(minutes=15)
            else:
                cur += timedelta(minutes=1)
            prev_local = (cur - timedelta(minutes=1)).astimezone(tz)
            continue

        # On a matching day, step minute-by-minute so DST spring-forward gaps are never skipped.
        if local.hour in spec["hours"] and local.minute in spec["minutes"]:
            return cur
        prev_local = local
        cur += timedelta(minutes=1)
    return None


def sync_policy_schedules(policy, schedule_cfg):
    """Validate and register `ActionScheduleEntry` rows when an enabled policy is approved."""
    entries = (schedule_cfg or {}).get("schedules") or []
    now = timezone.now()
    created = []
    for idx, item in enumerate(entries):
        cron_expr = item.get("cron") or ""
        tz_name = item.get("timezone") or "UTC"
        spec = parse_cron(cron_expr, timezone_name=tz_name)
        nxt = next_cron_utc(spec, now)
        row, _ = ActionScheduleEntry.objects.update_or_create(
            policy=policy,
            entry_index=idx,
            defaults={
                "repo": policy.repo,
                "cron_expr": spec["expr"],
                "timezone_name": spec["timezone_name"],
                "next_due_utc": nxt,
            },
        )
        created.append(row)
    return created


def evaluate_due_schedules(*, repo=None, now=None, limit=MAX_EVENT_OPS):
    """Fire due cron entries with downtime coalescing (latest slot wins) and unique slot ledger."""
    now = (now or timezone.now()).astimezone(dt_timezone.utc)
    qs = ActionScheduleEntry.objects.select_related("repo", "policy").filter(
        policy__enabled=True,
        next_due_utc__isnull=False,
        next_due_utc__lte=now,
    )
    if repo is not None:
        qs = qs.filter(repo=repo)

    fired = 0
    from . import definitions

    for entry in qs.order_by("next_due_utc", "id")[: max(1, min(int(limit), MAX_EVENT_OPS))]:
        # Only active latest policy per path may fire schedules
        latest_pol = definitions.latest_for_path(entry.repo, entry.policy.path)
        if latest_pol is None or latest_pol.pk != entry.policy_id or not latest_pol.enabled:
            ActionScheduleEntry.objects.filter(pk=entry.pk).update(next_due_utc=None)
            continue

        spec = parse_cron(entry.cron_expr, timezone_name=entry.timezone_name)
        due_slot = entry.next_due_utc.astimezone(dt_timezone.utc)
        skipped = 0
        latest_due = due_slot
        # Coalesce downtime: advance to the latest due slot <= now and count skipped slots.
        nxt = next_cron_utc(spec, latest_due)
        while nxt is not None and nxt <= now:
            skipped += 1
            latest_due = nxt
            nxt = next_cron_utc(spec, latest_due)

        origin_op = f"schedule:{entry.policy_id}:{entry.entry_index}:{latest_due.strftime('%Y%m%dT%H%MZ')}"
        with transaction.atomic():
            try:
                run_row, created = ActionScheduleRun.objects.get_or_create(
                    policy=entry.policy,
                    entry_index=entry.entry_index,
                    scheduled_utc=latest_due,
                    defaults={"repo": entry.repo},
                )
            except IntegrityError:
                created = False
                run_row = None

            if created and run_row is not None:
                ev = capture_sql_event(
                    entry.repo,
                    "schedule",
                    "scheduled",
                    origin_op,
                    actor=entry.repo.owner,
                    occurred_at=latest_due,
                    payload={
                        "cron": entry.cron_expr,
                        "timezone": entry.timezone_name,
                        "scheduled_utc": latest_due.isoformat(),
                        "skipped_slots": skipped,
                        "policy_id": entry.policy_id,
                    },
                    force_capture=True,
                )
                run_row.event = ev
                run_row.save(update_fields=["event"])
                fired += 1

            ActionScheduleEntry.objects.filter(pk=entry.pk).update(
                last_due_utc=latest_due,
                next_due_utc=nxt,
                skipped_slots=entry.skipped_slots + skipped,
            )
    return fired


# ---------------------------------------------------------------------------
# Pre-receive / Post-receive Git event capture
# ---------------------------------------------------------------------------

def begin_receive(repo, *, actor=None, origin="http_receive", operation_id=None):
    """Capture exact pre-receive ref baseline outside SQL, refusing enabled receives on failure.

    Must be called while holding the repository writer lock BEFORE Git mutates refs.
    Returns `(operation_id, ref_baseline, default_branch)` or `None` if repo has no enabled policies.
    """
    if not repo_has_actions_capture(repo):
        return None
    op_id = operation_id or uuid4().hex
    try:
        ref_map = sources.capture_refs(repo)
        default_ref, _ = sources.default_branch_info(repo)
    except (Problem, OSError) as exc:
        raise Problem(
            503,
            "actions_event_capture_unavailable",
            "Refusing push because Actions pre-receive ref capture could not be guaranteed.",
        ) from exc
    return {"operation_id": op_id, "origin": origin, "actor": actor, "ref_baseline": ref_map, "default_branch": default_ref}


def persist_pending_receive(repo, captured):
    """Store `ActionPendingReceive` inside the same transaction as `PendingReceive`."""
    if not captured:
        return None
    obj, _ = ActionPendingReceive.objects.update_or_create(
        repo=repo,
        defaults={
            "operation_id": captured["operation_id"],
            "origin": captured["origin"],
            "actor": captured["actor"],
            "ref_baseline": captured["ref_baseline"],
            "default_branch": captured["default_branch"],
        },
    )
    return obj


def _record_gap_event(repo, pending, reason):
    """Persist an explicit discovery_gap event and block cursor without fabricating a push."""
    origin_op = f"gap:{pending.operation_id}"
    ev, _ = ActionEvent.objects.get_or_create(
        repo=repo,
        origin_op=origin_op,
        occurrence=0,
        defaults={
            "event_name": "discovery_gap",
            "action": "unresolved",
            "actor": pending.actor,
            "occurred_at": pending.started,
            "visibility_version": repo.visibility_version,
            "mode_version": repo.mode_record.version,
            "payload": {"origin": pending.origin, "reason": reason},
            "is_gap": True,
            "status": "gap",
            "diagnostics": [{"reason": reason}],
        },
    )
    ActionEventCursor.objects.update_or_create(
        repo=repo,
        defaults={"unresolved_gap": True, "gap_event": ev},
    )
    return ev


def finish_receive(work, *, accept_gap=False):
    """Compare post-receive refs under the writer lock, pin objects, and commit per-ref ActionEvents."""
    repo = work.repo
    pending = ActionPendingReceive.objects.select_related("actor").filter(repo=repo).first()
    if pending is None:
        return []

    if pending.ref_baseline is None:
        if not accept_gap:
            raise Unavailable("Actions receive reconciliation (missing baseline)")
        with transaction.atomic():
            ev = _record_gap_event(repo, pending, "missing_pre_receive_baseline")
            pending.delete()
        return [ev]

    try:
        after_map = sources.capture_refs(repo)
        default_ref, default_oid = sources.default_branch_info(repo)
    except (Problem, OSError) as exc:
        if not accept_gap:
            raise
        with transaction.atomic():
            ev = _record_gap_event(repo, pending, f"post_receive_capture_failed:{exc}")
            pending.delete()
        return [ev]

    changes = sources.classify_ref_changes(repo, pending.ref_baseline, after_map)
    pre_default_ref = pending.default_branch or default_ref
    pre_default_oid = (
        (pending.ref_baseline.get(pre_default_ref) or {}).get("peeled")
        if isinstance(pending.ref_baseline, dict) and pre_default_ref
        else ""
    ) or default_oid
    created_events = []
    occurrence = 0
    origin_op = f"receive:{pending.operation_id}"

    # Pre-compute commits/tags to pin BEFORE deleting ActionPendingReceive so pin I/O failure keeps a recovery blocker!
    pins_to_install = []

    with transaction.atomic():
        repo_fresh = Repository.objects.select_related("mode_record").get(pk=repo.pk)
        for ch in changes:
            ref = ch["ref"]
            ref_type = ch["ref_type"]
            kind = ch["kind"]

            if kind == "created":
                ev_create, _ = ActionEvent.objects.get_or_create(
                    repo=repo_fresh,
                    origin_op=origin_op,
                    occurrence=occurrence,
                    defaults={
                        "event_name": "create",
                        "action": ref_type,
                        "actor": pending.actor,
                        "occurred_at": pending.started,
                        "visibility_version": repo_fresh.visibility_version,
                        "mode_version": repo_fresh.mode_record.version,
                        "ref": ref,
                        "before_oid": ch["before_oid"],
                        "after_oid": ch["after_oid"],
                        "peeled_commit": ch["peeled_commit"],
                        "payload": {
                            "ref": ref,
                            "ref_type": ref_type,
                            "default_branch": default_ref,
                            "default_oid": pre_default_oid,
                            "objecttype": ch["objecttype"],
                            "non_commit": ch["non_commit"],
                        },
                    },
                )
                created_events.append(ev_create)
                occurrence += 1
            elif kind == "deleted":
                ev_del, _ = ActionEvent.objects.get_or_create(
                    repo=repo_fresh,
                    origin_op=origin_op,
                    occurrence=occurrence,
                    defaults={
                        "event_name": "delete",
                        "action": ref_type,
                        "actor": pending.actor,
                        "occurred_at": pending.started,
                        "visibility_version": repo_fresh.visibility_version,
                        "mode_version": repo_fresh.mode_record.version,
                        "ref": ref,
                        "before_oid": ch["before_oid"],
                        "after_oid": ch["after_oid"],
                        "peeled_commit": "",
                        "payload": {
                            "ref": ref,
                            "ref_type": ref_type,
                            "default_branch": default_ref,
                            "default_oid": default_oid,
                        },
                    },
                )
                created_events.append(ev_del)
                occurrence += 1

            ev_push, _ = ActionEvent.objects.get_or_create(
                repo=repo_fresh,
                origin_op=origin_op,
                occurrence=occurrence,
                defaults={
                    "event_name": "push",
                    "action": kind,
                    "actor": pending.actor,
                    "occurred_at": pending.started,
                    "visibility_version": repo_fresh.visibility_version,
                    "mode_version": repo_fresh.mode_record.version,
                    "ref": ref,
                    "before_oid": ch["before_oid"],
                    "after_oid": ch["after_oid"],
                    "peeled_commit": ch["peeled_commit"],
                    "forced": ch["forced"],
                    "payload": {
                        "ref": ref,
                        "ref_type": ref_type,
                        "change_kind": kind,
                        "default_branch": pre_default_ref,
                        "default_oid": pre_default_oid if kind == "created" else default_oid,
                        "objecttype": ch["objecttype"],
                        "non_commit": ch["non_commit"],
                        "origin": pending.origin,
                    },
                },
            )
            created_events.append(ev_push)
            occurrence += 1
            if ch["peeled_commit"]:
                tag_oid = ch["after_oid"] if ch["objecttype"] == "tag" and ch["after_oid"] != ch["peeled_commit"] else ""
                pins_to_install.append((ev_push, ref, ch["peeled_commit"], tag_oid))
            elif kind == "deleted" and default_oid:
                pins_to_install.append((ev_push, default_ref or ref, default_oid, ""))

            if kind == "updated" and ref_type == "branch" and ch["peeled_commit"]:
                branch_name = ref.removeprefix("refs/heads/")
                open_pulls = Pull.objects.select_related("lifecycle").filter(
                    repo=repo_fresh,
                    head=branch_name,
                    lifecycle__state="open",
                )
                for pr in open_pulls:
                    if pr.external:
                        continue
                    ev_sync, _ = ActionEvent.objects.get_or_create(
                        repo=repo_fresh,
                        origin_op=origin_op,
                        occurrence=occurrence,
                        defaults={
                            "event_name": "pull_request",
                            "action": "synchronize",
                            "actor": pending.actor,
                            "occurred_at": pending.started,
                            "visibility_version": repo_fresh.visibility_version,
                            "mode_version": repo_fresh.mode_record.version,
                            "ref": f"refs/heads/{pr.base}",
                            "before_oid": ch["before_oid"],
                            "after_oid": ch["after_oid"],
                            "peeled_commit": ch["peeled_commit"],
                            "pull_number": pr.number,
                            "pull_generation": pr.lifecycle.generation,
                            "head_oid": ch["peeled_commit"],
                            "payload": {
                                "number": pr.number,
                                "head": pr.head,
                                "base": pr.base,
                                "external": False,
                                "origin": pending.origin,
                            },
                        },
                    )
                    created_events.append(ev_sync)
                    occurrence += 1

    # Install private source pins BEFORE clearing ActionPendingReceive so any I/O failure leaves a recovery blocker!
    for ev_obj, pin_ref_name, commit_oid, tag_oid in pins_to_install:
        existing = (
            repo.action_source_pins.filter(event=ev_obj, commit_oid=commit_oid, purged=False)
            .exclude(pin_ref="")
            .first()
        )
        try:
            if existing is not None:
                # A previous attempt may have committed the row and crashed before writing its refs.
                sources.ensure_pin_refs(repo, existing, tag_oid=tag_oid)
                continue
            sources.pin_source_commit(
                repo,
                event=ev_obj,
                ref=pin_ref_name,
                commit_oid=commit_oid,
                tag_oid=tag_oid,
            )
        except (Problem, OSError) as err:
            if not accept_gap:
                raise
            with transaction.atomic():
                gap_ev = _record_gap_event(repo, pending, f"pin_install_failed:{err}")
                pending.delete()
            return [gap_ev]

    with transaction.atomic():
        ActionPendingReceive.objects.filter(repo=repo, operation_id=pending.operation_id).delete()

    return created_events


# ---------------------------------------------------------------------------
# SQL-native lifecycle event capture (called inside originating transactions)
# ---------------------------------------------------------------------------

def capture_sql_event(
    repo,
    event_name,
    action,
    origin_op,
    *,
    occurrence=0,
    actor=None,
    occurred_at=None,
    ref="",
    before_oid="",
    after_oid="",
    peeled_commit="",
    forced=False,
    pull_number=None,
    pull_generation=None,
    head_oid="",
    base_oid="",
    payload=None,
    origin_run_id=None,
    force_capture=False,
):
    """Persist one deduplicated SQL-native ActionEvent inside the caller's transaction.

    Suppresses recursive automation events (when `origin_run_id` is set and the
    event is not an explicit bounded dispatch). Never called for private spaces.
    """
    if not force_capture and not repo_has_actions_capture(repo):
        return None
    if not hasattr(repo, "mode_record"):
        repo = Repository.objects.select_related("mode_record").get(pk=repo.pk)

    if origin_run_id is not None:
        if event_name in ("workflow_dispatch", "repository_dispatch"):
            suppressed = False
        elif event_name == "workflow_run":
            origin_run = ActionRun.objects.filter(pk=origin_run_id).only("event_name").first()
            suppressed = bool(origin_run is None or origin_run.event_name == "workflow_run")
        else:
            suppressed = True
    else:
        suppressed = False
    status = "suppressed" if suppressed else "pending"
    diags = [{"reason": "recursive_event_suppressed", "origin_run_id": origin_run_id}] if suppressed else []

    # Capture event-time default branch tip for default-branch SQL events so later pushes cannot shift their source.
    payload_dict = dict(payload) if isinstance(payload, dict) else {}
    if not peeled_commit and event_name in (
        "issues",
        "issue_comment",
        "discussion",
        "discussion_comment",
        "repository_dispatch",
        "schedule",
        "workflow_run",
        "pull_request_review",
        "release",
    ):
        dref, doid = sources.default_branch_info(repo)
        if doid:
            peeled_commit = doid
            payload_dict.setdefault("default_oid", doid)
        if not ref and dref:
            ref = dref
            payload_dict.setdefault("default_branch", dref)

    ev, _ = ActionEvent.objects.get_or_create(
        repo=repo,
        origin_op=origin_op[:96],
        occurrence=occurrence,
        defaults={
            "event_name": event_name,
            "action": (action or "")[:32],
            "actor": actor,
            "occurred_at": occurred_at or timezone.now(),
            "visibility_version": repo.visibility_version,
            "mode_version": repo.mode_record.version,
            "payload": _bounded_payload(payload_dict),
            "ref": (ref or "")[:255],
            "before_oid": (before_oid or "")[:40],
            "after_oid": (after_oid or "")[:40],
            "peeled_commit": (peeled_commit or "")[:40],
            "forced": bool(forced),
            "pull_number": pull_number,
            "pull_generation": pull_generation,
            "head_oid": (head_oid or "")[:40],
            "base_oid": (base_oid or "")[:40],
            "origin_run_id": origin_run_id,
            "status": status,
            "diagnostics": diags,
        },
    )
    return ev


def dispatch_repository_event(repo, actor, *, event_type, client_payload=None, request_id=""):
    """API helper for `POST /api/v1/repos/{id}/actions/dispatches` (`repository_dispatch`)."""
    authorized(actor, pk=repo.pk, capability="can_push")
    if not isinstance(event_type, str) or not (1 <= len(event_type.strip()) <= 100):
        raise invalid("event_type must be a non-empty string up to 100 characters.")
    if client_payload is not None and not isinstance(client_payload, dict):
        raise invalid("client_payload must be a JSON object.")
    origin_op = f"repo_dispatch:{request_id or uuid4().hex}"
    ev = capture_sql_event(
        repo,
        "repository_dispatch",
        event_type.strip(),
        origin_op,
        actor=actor.user,
        payload={"event_type": event_type.strip(), "client_payload": client_payload or {}},
        force_capture=True,
    )
    return serialize_event(ev)


def serialize_event(ev):
    return {
        "id": ev.pk,
        "origin_op": ev.origin_op,
        "occurrence": ev.occurrence,
        "event_name": ev.event_name,
        "action": ev.action,
        "actor": ev.actor.username if ev.actor else None,
        "occurred_at": ev.occurred_at,
        "ref": ev.ref,
        "before_oid": ev.before_oid,
        "after_oid": ev.after_oid,
        "peeled_commit": ev.peeled_commit,
        "forced": ev.forced,
        "pull_number": ev.pull_number,
        "pull_generation": ev.pull_generation,
        "head_oid": ev.head_oid,
        "base_oid": ev.base_oid,
        "is_gap": ev.is_gap,
        "status": ev.status,
        "processed_at": ev.processed_at,
        "diagnostics": ev.diagnostics,
    }


# ---------------------------------------------------------------------------
# Fair bounded event processor (32 ops / 30 s, backpressure, diagnostics)
# ---------------------------------------------------------------------------

def _fork_approval(ev):
    """The approval behind a fork pull request event, or None for an event the fork itself caused.

    Only events the approval endpoint captured (origin `fork_approval:<id>`) may run. SQL ties that
    origin to the approval's pull request, revision pair and the generation current at approval.
    """
    prefix, _, pk = ev.origin_op.partition(":")
    if prefix != "fork_approval" or not pk.isdigit():
        return None
    return ActionForkApproval.objects.select_related("revision").filter(pk=int(pk)).first()


def _resolve_event_source(work, ev):
    """Resolve exact commit, filter ref, and bounded diff info for one event under the writer lock."""
    from . import grants

    repo = work.repo
    payload = ev.payload or {}
    # Only event-time captures are trusted: a live default tip would let a later push, or a recreated
    # default branch, change which commit an older event runs.
    default_ref = str(payload.get("default_branch") or "")
    default_oid = str(payload.get("default_oid") or "")

    if ev.event_name == "push":
        if payload.get("non_commit"):
            return {"ok": False, "reason": "non_commit_ref_rejected"}
        change_kind = payload.get("change_kind") or ev.action
        if change_kind == "deleted":
            src_oid = default_oid
            if not sources.OID_RE.fullmatch(src_oid or ""):
                return {"ok": False, "reason": "missing_default_branch"}
            return {
                "ok": True,
                "source_commit": src_oid,
                "filter_ref": ev.ref,
                "diff_info": {"files": [], "truncated": False, "run_on_timeout": False, "unavailable": False},
                "historical": True,
            }
        commit_oid = ev.peeled_commit
        if not sources.OID_RE.fullmatch(commit_oid or ""):
            return {"ok": False, "reason": "missing_peeled_commit"}
        if not sources.has_pinned_source(repo, commit_oid):
            # SQL-captured pushes (e.g., verified merges or Hybrid direct pushes) pin lazily on first resolution
            # if the exact commit is present in Git.
            if payload.get("origin") in ("pull_merge", "hybrid_direct") and work.run(
                "cat-file", "-e", f"{commit_oid}^{{commit}}", missing_ok=True
            ) is not None:
                try:
                    sources.pin_source_commit(repo, event=ev, ref=ev.ref or default_ref, commit_oid=commit_oid)
                except (Problem, OSError):
                    return {"ok": False, "reason": "source_pin_unavailable"}
            else:
                return {"ok": False, "reason": "source_pin_unavailable"}
        if ev.ref.startswith("refs/tags/"):
            diff_info = {"files": [], "truncated": False, "run_on_timeout": False, "unavailable": False}
        elif change_kind == "created":
            captured_default_oid = default_oid
            diff_info = sources.diff_changed_files(
                repo, mode="new_branch", after_oid=commit_oid, default_oid=captured_default_oid
            )
        else:
            diff_info = sources.diff_changed_files(
                repo, mode="push_two_dot", before_oid=ev.before_oid, after_oid=commit_oid
            )
        return {
            "ok": True,
            "source_commit": commit_oid,
            "filter_ref": ev.ref,
            "diff_info": diff_info,
            "historical": True,
        }

    if ev.event_name == "pull_request":
        pull = Pull.objects.select_related("lifecycle").filter(repo=repo, number=ev.pull_number).first()
        if pull is None:
            return {"ok": False, "reason": "pull_not_found"}
        base_ref = f"refs/heads/{pull.base}"
        # A fork revision runs only through a member's approval of that revision, never on its own.
        approval = None
        if pull.external:
            if ev.action not in ("opened", "synchronize", "reopened"):
                return {"ok": False, "reason": "fork_event_held"}
            approval = _fork_approval(ev)
            if approval is None:
                return {"ok": False, "reason": "fork_approval_required"}
        # Recheck live tips for open PR events (or pinned proposal snapshot for forks)
        if ev.action in ("opened", "synchronize", "reopened"):
            if pull.lifecycle.state != "open":
                return {"ok": False, "reason": "pull_no_longer_open"}
            if ev.pull_generation is not None and pull.lifecycle.generation != ev.pull_generation:
                return {"ok": False, "reason": "pull_generation_superseded"}
            comp = work.comparison(pull)
            if not comp:
                return {"ok": False, "reason": "pull_comparison_unavailable"}
            base_oid = comp["base_oid"]
            head_oid = comp["head_oid"]
            # The approval covers the fork's code, its head. The base may have moved since the fork
            # published the revision; the run tests the approved head merged into the current base.
            if approval is not None and approval.revision.head_oid != head_oid:
                return {"ok": False, "reason": "fork_revision_changed"}
            merged = sources.build_test_merge(repo, base_oid, head_oid)
            if not merged["ok"]:
                return {"ok": False, "reason": merged["reason"]}
            merge_oid = merged["merge_oid"]
            merge_ref = f"refs/pull/{pull.number}/merge"
            try:
                sources.pin_source_commit(
                    repo,
                    event=ev,
                    ref=merge_ref,
                    commit_oid=merge_oid,
                    base_oid=base_oid,
                    head_oid=head_oid,
                    tree_oid=merged["tree_oid"],
                )
            except (Problem, OSError):
                return {"ok": False, "reason": "source_pin_failed"}
            diff_info = sources.diff_changed_files(
                repo, mode="pr_three_dot", base_oid=base_oid, head_oid=head_oid
            )
            return {
                "ok": True,
                "source_commit": merge_oid,
                "filter_ref": base_ref,
                "diff_info": diff_info,
                "base_oid": base_oid,
                "head_oid": head_oid,
                "merge_ref": merge_ref,
                "trust": grants.UNTRUSTED_FORK if approval is not None else "trusted",
            }
        # Closed (merged vs unmerged): unmerged prefers the retained PR merge pin, merged uses target commit.
        commit_oid = ""
        if not payload.get("merged"):
            retained = (
                repo.action_source_pins.filter(ref=f"refs/pull/{pull.number}/merge", purged=False)
                .order_by("-id")
                .first()
            )
            if retained is not None and sources.OID_RE.fullmatch(retained.commit_oid or ""):
                commit_oid = retained.commit_oid
        if not commit_oid:
            commit_oid = ev.peeled_commit or ev.after_oid or ev.head_oid
        if not sources.OID_RE.fullmatch(commit_oid or ""):
            return {"ok": False, "reason": "closed_pr_source_unavailable"}
        return {
            "ok": True,
            "source_commit": commit_oid,
            "filter_ref": base_ref,
            "diff_info": {"files": [], "truncated": False, "run_on_timeout": False, "unavailable": False},
        }

    if ev.event_name == "merge_group":
        # Only a candidate still under test for a waiting attempt is run; its commit is never rebuilt.
        # SQL invalidates the candidate as soon as its attempt ends without publishing.
        candidate = MergeCandidate.objects.select_related("attempt").filter(event=ev).first()
        if candidate is None or candidate.status != "testing":
            return {"ok": False, "reason": "queue_candidate_inactive"}
        try:
            sources.pin_source_commit(
                repo,
                event=ev,
                ref=candidate.logical_ref,
                commit_oid=candidate.candidate_oid,
                base_oid=candidate.base_oid,
                head_oid=candidate.head_oid,
                tree_oid=candidate.tree_oid,
            )
        except (Problem, OSError):
            return {"ok": False, "reason": "source_pin_failed"}
        return {
            "ok": True,
            "source_commit": candidate.candidate_oid,
            "filter_ref": candidate.logical_ref,
            "diff_info": {
                "files": [],
                "truncated": False,
                "run_on_timeout": False,
                "unavailable": False,
                "base_ref": candidate.attempt.target_ref,
            },
        }

    # create, delete, schedule, release, issues, issue_comment, pull_request_review, discussion, repository_dispatch, workflow_run
    if ev.event_name == "workflow_run":
        # Per GitHub Actions event table: workflow_run always evaluates workflow/source on the default branch,
        # while filtering branches against the producing run's head_branch.
        commit_oid = default_oid or ev.peeled_commit
        if not sources.OID_RE.fullmatch(commit_oid or ""):
            return {"ok": False, "reason": "missing_default_branch"}
        wf_path = str(payload.get("workflow_path") or "")
        wf_name = str(payload.get("workflow_name") or "")
        cands = [x for x in (wf_name, wf_path, wf_path.rsplit("/", 1)[-1] if wf_path else "") if x]
        return {
            "ok": True,
            "source_commit": commit_oid,
            "filter_ref": str(payload.get("head_branch") or ev.ref or default_ref),
            "diff_info": {
                "files": [],
                "truncated": False,
                "run_on_timeout": False,
                "unavailable": False,
                "workflow_candidates": cands,
            },
        }

    commit_oid = ev.peeled_commit or default_oid
    if not sources.OID_RE.fullmatch(commit_oid or ""):
        return {"ok": False, "reason": "missing_default_branch"}
    return {
        "ok": True,
        "source_commit": commit_oid,
        "filter_ref": ev.ref or default_ref,
        "diff_info": {"files": [], "truncated": False, "run_on_timeout": False, "unavailable": False},
    }


def _process_one_event(ev):
    """Evaluate one pending ActionEvent against enabled policies and persist diagnostics / admissions."""
    from . import admission, definitions, graph, grants, scheduler, validator

    if not ActionEvent.objects.filter(pk=ev.pk, status="pending").exists():
        return "already_processed"

    repo = Repository.objects.select_related("owner", "mode_record").get(pk=ev.repo_id)
    cursor, _ = ActionEventCursor.objects.get_or_create(repo=repo)
    if cursor.unresolved_gap:
        ev.diagnostics = [{"reason": "blocked_by_unresolved_gap", "gap_event_id": cursor.gap_event_id}]
        ev.save(update_fields=["diagnostics"])
        ActionEventCursor.objects.filter(repo=repo).update(updated_at=timezone.now())
        return "blocked_gap"

    policies = [p for p in definitions.latest(repo) if p.enabled]
    if ev.event_name == "schedule":
        # A schedule event belongs strictly to its captured policy_id (never triggers unrelated scheduled workflows).
        target_policy_id = (ev.payload or {}).get("policy_id")
        policies = [p for p in policies if p.pk == target_policy_id]

    if not policies:
        now = timezone.now()
        with transaction.atomic():
            claimed = ActionEvent.objects.filter(pk=ev.pk, status="pending").update(
                status="processed",
                processed_at=now,
                diagnostics=[{"reason": "no_enabled_policies"}],
            )
            if not claimed:
                return "already_processed"
            ActionEventCursor.objects.filter(repo=repo).update(
                last_event_id=max(cursor.last_event_id, ev.pk), updated_at=now
            )
        return "processed"

    # Backpressure check before validating/admitting
    active_waiting = ActionAttempt.objects.filter(
        repo=repo, status__in=("waiting", "leased", "running", "cleaning", "cancelling")
    ).count()
    if active_waiting >= scheduler.MAX_WAITING_RUNS_DEFAULT:
        ev.diagnostics = [{"reason": "queue_full", "waiting": active_waiting}]
        ev.save(update_fields=["diagnostics"])
        ActionEventCursor.objects.filter(repo=repo).update(updated_at=timezone.now())
        return "deferred_backpressure"

    # Read Git outside SQL under repository lock
    with locked(repo) as work:
        src = _resolve_event_source(work, ev)
        if not src["ok"]:
            now = timezone.now()
            with transaction.atomic():
                claimed = ActionEvent.objects.filter(pk=ev.pk, status="pending").update(
                    status="processed",
                    processed_at=now,
                    diagnostics=[{"reason": src["reason"]}],
                )
                if not claimed:
                    return "already_processed"
                ActionEventCursor.objects.filter(repo=repo).update(
                    last_event_id=max(cursor.last_event_id, ev.pk), updated_at=now
                )
            return "processed"

        source_commit = src["source_commit"]
        filter_ref = src["filter_ref"]
        diff_info = src["diff_info"]
        validated_by_policy = []
        for pol in policies:
            if ev.event_name not in (pol.triggers or []):
                validated_by_policy.append((pol, None, "trigger_not_in_policy"))
                continue
            try:
                val = validator.validate_at_commit(work, source_commit, pol.path)
            except Problem as err:
                validated_by_policy.append((pol, None, f"validation_error:{err.code}"))
                continue
            validated_by_policy.append((pol, val, None))

    # Atomically claim the pending event before committing any admissions so concurrent workers cannot duplicate runs.
    diags = []
    to_advance = []
    now = timezone.now()
    with transaction.atomic():
        claimed = ActionEvent.objects.filter(pk=ev.pk, status="pending").update(
            status="processed", processed_at=now
        )
        if not claimed:
            return "already_processed"

        repo = Repository.objects.select_related("owner", "mode_record").get(pk=repo.pk)
        for pol, val, err_reason in validated_by_policy:
            if err_reason is not None:
                diags.append({"path": pol.path, "policy_id": pol.pk, "matched": False, "reason": err_reason})
                continue
            trigger_cfgs = val.get("trigger_configs") or {}
            ev_cfg = trigger_cfgs.get(ev.event_name)
            if ev_cfg is None and ev.event_name != "pull_request_target":
                diags.append({"path": pol.path, "policy_id": pol.pk, "matched": False, "reason": "trigger_missing_at_commit"})
                continue
            matched, reason = evaluate_trigger_filters(
                ev.event_name,
                ev.action,
                filter_ref,
                diff_info.get("files") or [],
                ev_cfg,
                diff_info=diff_info,
            )
            if not matched:
                diags.append({"path": pol.path, "policy_id": pol.pk, "matched": False, "reason": reason})
                continue

            # Pre-plan automatic job before admission so ActionAttempt is inserted directly in "waiting"
            # (respecting the immutable pending->waiting SQLite transition guard).
            planned = None
            if val.get("status") == "valid" and getattr(settings, "ACTIONS_ENABLED", False):
                event_fields = {
                    "event_name": ev.event_name,
                    "event_action": ev.action,
                    "event_ref": filter_ref,
                    "merge_ref": src.get("merge_ref") or "",
                    "historical": bool(src.get("historical")),
                    "event_trust": src.get("trust") or "trusted",
                }
                try:
                    templates, calls = graph.build_templates(
                        val, scheduler._template_builder(val, {}, repo, pol, event=event_fields)
                    )
                except Problem:
                    templates = None
                if templates is not None:
                    current_waiting = ActionAttempt.objects.filter(
                        repo=repo, status__in=("waiting", "leased", "running", "cleaning", "cancelling")
                    ).count()
                    if current_waiting < scheduler.queue_limit(templates):
                        planned = (templates, calls)

            event_key = f"event:{ev.pk}"
            attempt = admission.admit(
                repo,
                None,
                event_key=event_key,
                event_name=ev.event_name,
                path=pol.path,
                source_commit=source_commit,
                validated=val,
                trigger_kind="automatic",
                inputs={"event_id": ev.pk, "action": ev.action, "ref": filter_ref},
                initial_status="waiting" if planned is not None else "pending",
                initial_reason="queued_from_event" if planned is not None else None,
                # An approved fork run acts for the member who approved it, not the owner.
                event_actor=ev.actor if src.get("trust") == grants.UNTRUSTED_FORK else None,
            )
            queued_job = False
            if attempt.status == "waiting" and planned is not None:
                scheduler.start_graph(
                    attempt, planned[0], calls=planned[1], workflow_concurrency=val.get("workflow_concurrency")
                )
                to_advance.append(attempt.pk)
                queued_job = True
            diags.append(
                {
                    "path": pol.path,
                    "policy_id": pol.pk,
                    "matched": True,
                    "reason": reason,
                    "attempt_id": attempt.pk,
                    "attempt_status": attempt.status,
                    "queued_job": queued_job,
                }
            )

        ActionEvent.objects.filter(pk=ev.pk).update(diagnostics=diags)
        ActionEventCursor.objects.filter(repo=repo).update(
            last_event_id=max(cursor.last_event_id, ev.pk), updated_at=now
        )
    for attempt_id in to_advance:
        graph.advance_quietly(attempt_id)
    return "processed"


def process_events(*, repo=None, limit=MAX_EVENT_OPS, deadline_seconds=MAX_EVENT_SECONDS):
    """Evaluate due schedules, fairly process pending ActionEvents round-robin, and expire pins."""
    limit = max(1, min(int(limit), MAX_EVENT_OPS))
    deadline = time.monotonic() + min(float(deadline_seconds), MAX_EVENT_SECONDS)
    summary = {
        "schedules_fired": 0,
        "events_processed": 0,
        "events_deferred": 0,
        "events_blocked_gap": 0,
        "pins_purged": 0,
        "operations": 0,
    }

    fired = evaluate_due_schedules(repo=repo, limit=limit)
    summary["schedules_fired"] = fired
    summary["operations"] += fired

    # Durable fair ordering across repositories: least-recently-served cursor first so later repos never starve.
    pending_qs = ActionEvent.objects.filter(status="pending")
    if repo is not None:
        pending_qs = pending_qs.filter(repo=repo)
    raw_repo_ids = list(pending_qs.values_list("repo_id", flat=True).distinct())
    cursors = {
        c.repo_id: c.updated_at
        for c in ActionEventCursor.objects.filter(repo_id__in=raw_repo_ids).only("repo_id", "updated_at")
    }
    epoch = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
    repo_ids = sorted(raw_repo_ids, key=lambda rid: (cursors.get(rid, epoch), rid))

    queues = {
        rid: list(
            ActionEvent.objects.filter(repo_id=rid, status="pending").order_by("id")[:limit]
        )
        for rid in repo_ids
    }
    while summary["operations"] < limit and time.monotonic() < deadline:
        progressed = False
        for rid in list(repo_ids):
            if summary["operations"] >= limit or time.monotonic() >= deadline:
                break
            q = queues.get(rid)
            if not q:
                continue
            ev = q.pop(0)
            outcome = _process_one_event(ev)
            summary["operations"] += 1
            progressed = True
            if outcome == "processed":
                summary["events_processed"] += 1
            elif outcome == "deferred_backpressure":
                summary["events_deferred"] += 1
                queues[rid] = []  # Skip remaining queued events for this saturated repo this round
            elif outcome == "blocked_gap":
                summary["events_blocked_gap"] += 1
                queues[rid] = []
        if not progressed:
            break

    if summary["operations"] < limit and time.monotonic() < deadline:
        purged = sources.expire_pins(repo=repo, limit=limit - summary["operations"])
        summary["pins_purged"] = purged
        summary["operations"] += purged

    return summary
