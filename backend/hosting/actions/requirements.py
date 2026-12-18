"""Actions jobs required by a protected branch rule, and the one predicate that decides them.

Summaries, merge acceptance and the final check before publication all call `checks`, so they
cannot disagree. A requirement names a workflow path and a stable job ID; every matrix cell of
that job must have succeeded in the latest attempt of the newest pull_request run for the pull
request's current generation and exact base and head, admitted under the path's current policy.
Anything else blocks: no run, a run of another pair, an unfinished, cancelled or unrecoverable
attempt, a cell copied from a run under an older policy, a pending or failed planning record, a
skipped, cancelled or failed cell (including a failure tolerated by `continue-on-error`), a
result published without authority, or a policy that changed since the run.
"""

import re

from ..errors import Problem, invalid
from ..membership import log
from ..models import ActionEvent, ActionPolicy, ActionRequirements, ActionRun, ActionSourcePin, MergeCandidate

# The review rules import this module, and the Actions modules that hold these rules import the
# merge code, so the values are repeated here; test_actions_m8_requirements checks they match.
WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/\\$@\0]+\.(?:yml|yaml)\Z")
MAX_JOB_KEY = 128

MAX_REQUIREMENTS = 16
JOB_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:/[A-Za-z_][A-Za-z0-9_-]*)*")
RUNNING = ("waiting", "leased", "running", "cleaning", "cancelling")


def required(rule):
    """The rule's required jobs as `{"path", "job"}` dicts, sorted; empty if unprotected."""
    if not rule.pk or not rule.protected:
        return []
    return ActionRequirements.objects.filter(policy=rule).values_list("jobs", flat=True).first() or []


def queue_required(rule):
    """True if queued merges into `rule`'s branch must pass the jobs again on a queue candidate."""
    # SQL keeps the flag on protected, queue-only rules only.
    return bool(rule.pk and ActionRequirements.objects.filter(policy=rule, queue=True).exists())


def _latest_policy(repo, path):
    return ActionPolicy.objects.filter(repo=repo, path=path).order_by("-version").first()


def _usable(policy, event="pull_request"):
    return policy is not None and policy.enabled and event in (policy.triggers or [])


def parse(raw):
    """Parse newline-separated `path:job` lines into sorted requirement dicts."""
    jobs = []
    for line in raw.split("\n") if raw else []:
        path, sep, job = line.rpartition(":")
        if (
            not sep
            or not WORKFLOW_PATH.fullmatch(path)
            or len(path) > 255
            or len(job) > MAX_JOB_KEY
            or not JOB_KEY.fullmatch(job)
        ):
            raise invalid("Each line must be a workflow path, a colon and a job ID.")
        jobs.append({"path": path, "job": job})
    keys = [(j["path"], j["job"]) for j in jobs]
    if len(jobs) > MAX_REQUIREMENTS or len(set(keys)) != len(keys):
        raise invalid(f"List at most {MAX_REQUIREMENTS} distinct jobs.")
    return sorted(jobs, key=lambda j: (j["path"], j["job"]))


def require(rule, user, data, version, queue=False):
    """Replace the rule's required jobs and queue flag if `version` is current; advances the version."""
    if rule.version != version:
        raise Problem(409, "policy_changed", "The branch rule changed. Refresh the rule.")
    jobs = parse(data)
    if queue and not jobs:
        raise invalid("Queue checks need at least one required job.")
    if queue and not rule.queue_only:
        raise invalid("Queue checks need a branch rule that merges only through the queue.")
    if queue and rule.repo.mode_record.mode == "hybrid":
        raise invalid("Queue checks are not available for Hybrid repositories.")
    if jobs:
        if not rule.protected:
            raise invalid("Only a protected branch can require Actions jobs.")
        for path in {j["path"] for j in jobs}:
            policy = _latest_policy(rule.repo, path)
            if not _usable(policy):
                raise invalid(f"{path} has no enabled policy that runs on pull_request.")
            if queue and not _usable(policy, "merge_group"):
                raise invalid(f"{path} has no enabled policy that runs on merge_group.")
    if required(rule) == jobs and queue_required(rule) == queue:
        return
    if jobs:
        ActionRequirements.objects.update_or_create(policy=rule, defaults={"jobs": jobs, "queue": queue})
    else:
        ActionRequirements.objects.filter(policy=rule).delete()
    rule.version += 1
    rule.save(update_fields=["version"])
    log(rule.repo, user, "Change required Actions jobs", f"Policy {rule.pk} (v{rule.version})")


def _runs(repo, pull, revision):
    """pull_request runs of this generation that tested the merge built from exactly `revision`.

    An event can hold more than one pin when two processors resolve it around a branch move; only
    the pin whose commit the run actually tested speaks for that run.
    """
    events = ActionEvent.objects.filter(
        repo=repo,
        event_name="pull_request",
        pull_number=pull.number,
        pull_generation=pull.lifecycle.generation,
    ).values_list("pk", flat=True)
    tested = set(
        ActionSourcePin.objects.filter(
            repo=repo,
            event_id__in=list(events),
            base_oid=revision["base_oid"],
            head_oid=revision["head_oid"],
        ).values_list("event_id", "commit_oid")
    )
    runs = ActionRun.objects.filter(
        repo=repo, event_name="pull_request", event_key__in=[f"event:{pk}" for pk, _ in tested]
    ).order_by("-number")
    return [run for run in runs if (int(run.event_key.removeprefix("event:")), run.source_commit) in tested]


def _verdict(attempt, policy, job):
    """(status, reason, cells) for one required job in the run's latest attempt.

    The attempt itself must have finished and not been cancelled or left for recovery, because a
    partial rerun starts with copies of the jobs it does not repeat. A copied cell counts only if
    the job it was copied from ran under the current policy.
    """
    if attempt.policy_id != policy.pk:
        return "stale", "policy_changed", []
    rows = attempt.jobs.select_related("reused_from__attempt").filter(job_id=job)
    cells = sorted(rows, key=lambda row: row.matrix_key)
    summary = [
        {"matrix_key": row.matrix_key, "status": row.status, "conclusion": row.conclusion} for row in cells
    ]
    if attempt.status in ("pending",) + RUNNING:
        return "pending", attempt.reason or "queued", summary
    if attempt.status not in ("succeeded", "failed"):
        return ("cancelled" if attempt.status == "cancelled" else "failure"), f"attempt_{attempt.status}", summary
    if not cells:
        return "missing", attempt.reason or "job_not_planned", summary
    for row in cells:
        if row.status == "succeeded" and row.published_at is None:
            return "failure", "unverified", summary
        if row.status != "succeeded":
            return {"skipped": "skipped", "cancelled": "cancelled"}.get(row.status, "failure"), row.reason, summary
        if row.reused_from is not None and row.reused_from.attempt.policy_id != policy.pk:
            return "stale", "policy_changed", summary
    return "success", "", summary


def _evaluate(rule, runs, event, *, ready=True, no_run=("missing", "no_run_for_revision")):
    items = []
    for req in required(rule):
        item = {**req, "status": "missing", "reason": "", "run_id": None, "attempt_number": None, "cells": []}
        policy = _latest_policy(rule.repo, req["path"])
        run = next((row for row in runs if row.path == req["path"]), None)
        if not _usable(policy, event):
            item.update(status="disabled", reason="workflow_disabled")
        elif not ready:
            item.update(reason="comparison_unavailable")
        elif run is None:
            item.update(status=no_run[0], reason=no_run[1])
        else:
            attempt = run.attempts.order_by("-attempt_number").first()
            status, reason, cells = _verdict(attempt, policy, req["job"])
            item.update(
                status=status, reason=reason, cells=cells, run_id=run.pk, attempt_number=attempt.attempt_number
            )
        items.append(item)
    return items


def checks(rule, pull, revision):
    """One item per required job with its status; only `success` satisfies the requirement."""
    if not required(rule):
        return []
    return _evaluate(rule, _runs(rule.repo, pull, revision) if revision else [], "pull_request", ready=bool(revision))


def satisfied(rule, pull, revision):
    return all(item["status"] == "success" for item in checks(rule, pull, revision))


def queue_checks(rule, candidate):
    """The required jobs on the newest merge_group run of `candidate`'s event.

    The event names exactly one candidate, whose commit is never rebuilt, so its runs tested that
    commit. Until the event has been processed, a job without a run is pending rather than missing.
    """
    runs = ActionRun.objects.filter(
        repo=rule.repo, event_name="merge_group", event_key=f"event:{candidate.event_id}"
    ).order_by("-number")
    waiting = ActionEvent.objects.filter(pk=candidate.event_id, status="pending").exists()
    return _evaluate(
        rule,
        runs,
        "merge_group",
        no_run=("pending", "event_pending") if waiting else ("missing", "no_run_for_candidate"),
    )


def queue_verdict(rule, candidate):
    """`success` when every job passed on the candidate, `pending` while any may still pass, else `failure`."""
    statuses = {item["status"] for item in queue_checks(rule, candidate)}
    if statuses == {"success"}:
        return "success"
    return "pending" if statuses <= {"success", "pending"} else "failure"


def active_candidate(pull):
    """The candidate of the pull request's waiting queued attempt, if one is under test."""
    return (
        MergeCandidate.objects.filter(attempt__pull=pull, attempt__status="waiting", status="testing")
        .select_related("attempt")
        .first()
    )
