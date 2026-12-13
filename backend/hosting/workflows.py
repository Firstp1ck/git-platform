"""Immutable definitions and the runner predicate shared by reviews and publication."""

import json
import re
from datetime import UTC, datetime

from django.db.models import Max
from django.utils import timezone

from . import artifact_store
from .api import unique_fields
from .errors import Limit, Problem, invalid, missing
from .membership import log
from .models import Run, Workflow, WorkflowRequirements

NAME = r"[a-z0-9][a-z0-9_-]{0,31}"
TRIGGERS = ("manual", "external", "branch", "pull", "schedule")
SIZE = 16 * 1024


def changed():
    return Problem(409, "workflow_changed", "Refresh the workflow and check the new version.")


def unavailable():
    return Problem(409, "run_unavailable", "Refresh the run and its source.")


def version(value):
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", value):
        raise invalid()
    return int(value)


def latest(repo):
    rows = Workflow.objects.filter(repo=repo)
    ids = rows.values("name").annotate(last=Max("id")).values("last")
    return rows.filter(pk__in=ids).select_related("author")


def lookup(repo, pk):
    row = Workflow.objects.filter(repo=repo, pk=pk).select_related("author").first()
    if not row:
        raise missing()
    return row


def enabled(row):
    if (
        not row.enabled
        or Workflow.objects.filter(
            repo_id=row.repo_id, name=row.name, version__gt=row.version, enabled=False
        ).exists()
    ):
        return False
    return all(
        enabled(lookup(row.repo_id, s["uses"])) for s in row.definition["steps"] if "uses" in s
    )


def current(repo, pk, trigger=None):
    row = lookup(repo, pk)
    if Workflow.objects.filter(repo=repo, name=row.name, version__gt=row.version).exists():
        raise changed()
    if not enabled(row):
        raise Problem(409, "workflow_disabled", "Publish an enabled definition first.")
    if trigger and trigger not in row.definition["triggers"]:
        raise unavailable()
    return row


def slot(interval):
    return int(timezone.now().timestamp()) // (60 * interval)


def serialize(row, *, private=False):
    def command_data(step):
        if private or "space" not in step.get("artifact", {}):
            return step
        return step | {"artifact": {"filename": step["artifact"]["filename"], "restricted": True}}

    active = enabled(row)
    interval = row.definition["interval"]
    boundary = None
    if (
        active
        and interval
        and not Workflow.objects.filter(
            repo_id=row.repo_id, name=row.name, version__gt=row.version
        ).exists()
    ):
        boundary = datetime.fromtimestamp((slot(interval) + 1) * 60 * interval, UTC)
    return dict(
        id=row.pk,
        name=row.name,
        version=row.version,
        enabled=active,
        author=row.author.username,
        created_at=row.created_at,
        definition=row.definition | {"steps": [command_data(s) for s in row.definition["steps"]]},
        expanded=[command_data(s) for s in row.expanded],
        next_at=boundary,
    )


def compact_limit(data):
    if len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) > SIZE:
        raise Limit()


def parse(raw):
    if len(raw.encode()) > SIZE:
        raise Limit()
    try:
        obj = json.loads(raw, object_pairs_hook=unique_fields)
        compact_limit(obj)
    except (ValueError, RecursionError):
        raise invalid() from None
    if not isinstance(obj, dict) or obj.keys() != {"branch", "triggers", "interval", "steps"}:
        raise invalid()
    branch, triggers, interval = obj["branch"], obj["triggers"], obj["interval"]
    if (
        not isinstance(branch, str)
        or "\0" in branch
        or not isinstance(triggers, list)
        or any(t not in TRIGGERS for t in triggers)
        or len(triggers) != len(set(triggers))
    ):
        raise invalid()
    if type(interval) is not int or (
        not 5 <= interval <= 10080 if "schedule" in triggers else interval != 0
    ):
        raise invalid()
    return obj


def command(step):
    if "artifact" in step:
        artifact_store.validate(step["artifact"])
    if step.keys() - {"artifact"} != {"name", "argv", "seconds"}:
        raise invalid()
    name, args, seconds = step["name"], step["argv"], step["seconds"]
    if (
        not isinstance(name, str)
        or not re.fullmatch(NAME, name)
        or type(seconds) is not int
        or not 1 <= seconds <= 60
    ):
        raise invalid()
    if (
        not isinstance(args, list)
        or not args
        or any(not isinstance(arg, str) or "\0" in arg for arg in args)
    ):
        raise invalid()
    if len(args) > 32 or any(len(arg.encode()) > 512 for arg in args):
        raise Limit()
    if not args[0].startswith("/usr/bin/") or any(
        p in ("", ".", "..") for p in args[0].split("/")[1:]
    ):
        raise invalid()


def expand(repo, steps, parents=()):
    if not isinstance(steps, list) or not steps:
        raise invalid()
    if len(steps) > 8 or len(parents) > 4:
        raise Limit()
    for step in steps:
        if not isinstance(step, dict):
            raise invalid()
        if step.keys() == {"uses"}:
            pk = step["uses"]
            if type(pk) is not int or not 0 < pk < 10**18 or pk in parents:
                raise invalid()
            dep = Workflow.objects.filter(repo=repo, pk=pk).first()
            if not dep or dep.definition["triggers"] or not enabled(dep):
                raise invalid()
            yield from expand(repo, dep.definition["steps"], (*parents, pk))
        else:
            command(step)
            yield step


def prepare(repo, name, expected, definition):
    if not re.fullmatch(NAME, name):
        raise invalid()
    previous = Workflow.objects.filter(repo=repo, name=name).last()
    if version(expected) != (previous.version if previous else 0):
        raise changed()
    if not previous and Workflow.objects.filter(repo=repo, version=1).count() >= 32:
        raise Limit()
    expanded = []
    for step in expand(repo, definition["steps"]):
        expanded.append(step)
        if len(expanded) > 8 or sum(s["seconds"] for s in expanded) > 120:
            raise Limit()
    artifacts = [s["artifact"] for s in expanded if "artifact" in s]
    if len({a["filename"] for a in artifacts}) != len(artifacts):
        raise invalid("Each step must save a different filename.")
    if not all(artifact_store.current(repo, a) for a in artifacts):
        raise invalid("Check the private space and review its current audience version.")
    compact_limit(expanded)
    if len({s["name"] for s in expanded}) != len(expanded):
        raise invalid()
    return expanded


def publish(repo, actor, name, number, definition, expanded, active=True):
    row = Workflow.objects.create(
        repo=repo,
        author=actor.user,
        name=name,
        version=number,
        definition=definition,
        expanded=expanded,
        enabled=active,
    )
    log(
        repo,
        actor.user,
        "Publish workflow" if active else "Disable workflow",
        f"{name} (v{number})",
    )
    return {"id": row.pk}


def required(rule):
    if not rule.pk or not rule.protected:
        return []
    return (
        WorkflowRequirements.objects.filter(policy=rule).values_list("names", flat=True).first()
        or []
    )


def compatible(row, branch):
    return (
        row.definition["branch"] == branch and "pull" in row.definition["triggers"] and enabled(row)
    )


def require(rule, user, data):
    if rule.version != version(data["version"]):
        raise Problem(409, "policy_changed", "The branch rule changed. Refresh the rule.")
    names = sorted(data["workflows"].split(",")) if data["workflows"] else []
    if names:
        if not rule.protected or len(names) > 16 or len(set(names)) != len(names):
            raise invalid()
        rows = list(latest(rule.repo).filter(name__in=names))
        if len(rows) != len(names) or not all(compatible(row, rule.branch) for row in rows):
            raise invalid()
    if required(rule) != names:
        if names:
            WorkflowRequirements.objects.update_or_create(policy=rule, defaults={"names": names})
        else:
            WorkflowRequirements.objects.filter(policy=rule).delete()
        rule.version += 1
        rule.save(update_fields=["version"])
        log(rule.repo, user, "Change required workflows", f"Policy {rule.pk} (v{rule.version})")
    return {"ok": True}


def checks(rule, pull, revision):
    names = required(rule)
    if not names:
        return []
    results = []
    for row in latest(rule.repo_id).filter(name__in=names).order_by("name"):
        active = compatible(row, rule.branch)
        run = None
        if active and revision:
            run = (
                Run.objects.filter(
                    workflow=row,
                    trigger="pull",
                    pull=pull,
                    generation=pull.lifecycle.generation,
                    base_oid=revision["base_oid"],
                    oid=revision["head_oid"],
                )
                .only("status")
                .last()
            )
        results.append(
            dict(
                name=row.name,
                workflow_id=row.pk,
                enabled=active,
                run_id=run.pk if run else None,
                status=run.status if run else None,
            )
        )
    return results
