"""Exclusive owner of ActionDefinition, ActionPin, and ActionPolicy records."""

import re

from django.db.models import Max

from ..access import forbidden
from ..errors import Problem, invalid, missing
from ..membership import log
from ..models import ActionDefinition, ActionPin, ActionPolicy
from . import admission


def policy_changed():
    return Problem(
        409,
        "actions_policy_changed",
        "Refresh the Actions workflow policy and inspect the latest version.",
    )


def policy_disabled():
    return Problem(
        409,
        "actions_policy_disabled",
        "Approve an enabled Actions policy revision first.",
    )


def validation_failed(status, diagnostics):
    detail = (
        diagnostics[0]["reason"]
        if diagnostics
        else f"Workflow validation returned {status}."
    )
    return Problem(400, f"actions_{status}", detail)


def parse_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,17}", value):
        raise invalid("Expected a non-negative integer policy version.")
    return int(value)


def ensure_unrestricted_owner(actor, repo):
    """Only unrestricted active repository owners may approve or disable Actions policies."""
    if (
        actor.user is None
        or actor.scoped
        or actor.external
        or actor.read_only
        or actor.user.pk != repo.owner_id
        or not actor.user.is_active
    ):
        raise forbidden()


def latest(repo):
    """Return the latest ActionPolicy row per workflow path in repo."""
    rows = ActionPolicy.objects.filter(repo=repo)
    ids = rows.values("path").annotate(last=Max("id")).values("last")
    return rows.filter(pk__in=ids).select_related("author", "definition")


def latest_for_path(repo, path):
    return (
        ActionPolicy.objects.filter(repo=repo, path=path)
        .select_related("author", "definition")
        .order_by("-version")
        .first()
    )


def lookup(repo, policy_id):
    row = (
        ActionPolicy.objects.filter(repo=repo, pk=policy_id)
        .select_related("author", "definition")
        .first()
    )
    if row is None:
        raise missing()
    return row


def history(repo, path):
    return (
        ActionPolicy.objects.filter(repo=repo, path=path)
        .select_related("author", "definition")
        .order_by("-id")
    )


def _pin_specs(validated):
    """Build canonical ActionPin records from a validated workflow report."""
    specs = []
    for dep in validated["local_dependencies"]:
        specs.append(
            {
                "call_path": dep["file"],
                "kind": dep["kind"],
                "requested_ref": f"./{dep['file']}",
                "resolved_ref": dep["file"],
                "content_sha256": dep.get("tree_sha256") or dep["sha256"],
                "source_authority": "repository",
            }
        )
    for pin in validated["pins"]:
        specs.append(
            {
                "call_path": f"remote:{pin['ref']}",
                "kind": "remote_action",
                "requested_ref": pin["ref"],
                "resolved_ref": pin["commit"],
                "content_sha256": pin.get("content_sha256") or "",
                "source_authority": "reviewed_pin",
            }
        )
    specs.sort(key=lambda item: (item["call_path"], item["requested_ref"]))
    return specs


def _changed_pins(existing_policy, validated):
    """Compare validated files and pins against the latest existing policy for this path."""
    if existing_policy is None:
        return {
            "files_added": [f["file"] for f in validated["files"]],
            "files_removed": [],
            "files_modified": [],
            "pins_added": [p["ref"] for p in validated["pins"]],
            "pins_removed": [],
            "pins_modified": [],
        }
    prev_files = {
        f["file"]: (f["sha256"], f.get("tree_sha256", ""))
        for f in existing_policy.definition.files
    }
    curr_files = {
        f["file"]: (f["sha256"], f.get("tree_sha256", ""))
        for f in validated["files"]
    }
    prev_pins = {
        p.requested_ref: p.resolved_ref
        for p in existing_policy.definition.pins.filter(kind="remote_action")
    }
    curr_pins = {p["ref"]: p["commit"] for p in validated["pins"]}
    return {
        "files_added": sorted(k for k in curr_files if k not in prev_files),
        "files_removed": sorted(k for k in prev_files if k not in curr_files),
        "files_modified": sorted(
            k for k in curr_files if k in prev_files and curr_files[k] != prev_files[k]
        ),
        "pins_added": sorted(k for k in curr_pins if k not in prev_pins),
        "pins_removed": sorted(k for k in prev_pins if k not in curr_pins),
        "pins_modified": sorted(
            k for k in curr_pins if k in prev_pins and curr_pins[k] != prev_pins[k]
        ),
    }


def serialize_pin(pin):
    return {
        "call_path": pin.call_path,
        "kind": pin.kind,
        "requested_ref": pin.requested_ref,
        "resolved_ref": pin.resolved_ref,
        "content_sha256": pin.content_sha256,
        "source_authority": pin.source_authority,
    }


def serialize_policy(policy, *, include_pins=False):
    defn = policy.definition
    data = {
        "id": policy.pk,
        "path": policy.path,
        "version": policy.version,
        "enabled": policy.enabled,
        "executable": False,
        "author": policy.author.username,
        "created_at": policy.created_at,
        "source_commit": defn.source_commit,
        "root_sha256": defn.root_sha256,
        "graph_sha256": defn.graph_sha256,
        "approval_fingerprint": policy.approval_fingerprint,
        "triggers": policy.triggers,
        "runner_pools": policy.runner_pools,
        "max_permissions": policy.max_permissions,
        "limits": defn.limits,
        "engine_revision": defn.engine_revision,
        "files": defn.files,
    }
    if include_pins:
        data["pins"] = [
            serialize_pin(pin)
            for pin in defn.pins.order_by("call_path", "requested_ref")
        ]
    return data


def build_preview(repo, validated):
    """Build the M1 validate/preview payload without mutating any table."""
    existing = latest_for_path(repo, validated["path"])
    matches = (
        existing is not None
        and existing.enabled
        and validated["status"] == "valid"
        and existing.approval_fingerprint == validated["approval_fingerprint"]
    )
    return {
        "version": 1,
        "executable": False,
        "status": validated["status"],
        "path": validated["path"],
        "source_commit": validated["source_commit"],
        "root_sha256": validated["root_sha256"],
        "graph_sha256": validated["graph_sha256"],
        "approval_fingerprint": validated["approval_fingerprint"],
        "engine_revision": validated["engine_revision"],
        "triggers": validated["triggers"],
        "runner_pools": validated["runner_pools"],
        "max_permissions": validated["max_permissions"],
        "jobs": validated["jobs"],
        "files": validated["files"],
        "pins": validated["pins"],
        "local_dependencies": validated["local_dependencies"],
        "limits": validated["limits"],
        "diagnostics": validated["diagnostics"],
        "changed_pins": _changed_pins(existing, validated),
        "current_policy": (
            {
                "id": existing.pk,
                "version": existing.version,
                "enabled": existing.enabled,
                "approval_fingerprint": existing.approval_fingerprint,
                "source_commit": existing.definition.source_commit,
                "matches_active_approval": matches,
            }
            if existing is not None
            else None
        ),
    }


def record_definition(repo, validated):
    """Persist or reuse an immutable ActionDefinition and its ActionPin closure."""
    existing = ActionDefinition.objects.filter(
        repo=repo,
        path=validated["path"],
        source_commit=validated["source_commit"],
        graph_sha256=validated["graph_sha256"],
    ).first()
    if existing is not None:
        return existing
    defn = ActionDefinition.objects.create(
        repo=repo,
        path=validated["path"],
        source_commit=validated["source_commit"],
        root_bytes=validated["root_bytes"],
        root_sha256=validated["root_sha256"],
        graph_sha256=validated["graph_sha256"],
        approval_fingerprint=validated["approval_fingerprint"],
        files=validated["files"],
        triggers=validated["triggers"],
        runner_pools=validated["runner_pools"],
        max_permissions=validated["max_permissions"],
        limits=validated["limits"],
        engine_revision=validated["engine_revision"],
    )
    for spec in _pin_specs(validated):
        ActionPin.objects.create(definition=defn, repo=repo, **spec)
    return defn


def approve(repo, actor, expected_version, validated):
    """Approve a validated workflow revision by appending a new enabled ActionPolicy."""
    ensure_unrestricted_owner(actor, repo)
    if validated["status"] != "valid":
        raise validation_failed(validated["status"], validated["diagnostics"])
    existing = latest_for_path(repo, validated["path"])
    current_version = existing.version if existing is not None else 0
    if current_version != expected_version:
        raise policy_changed()
    defn = record_definition(repo, validated)
    policy = ActionPolicy.objects.create(
        repo=repo,
        path=validated["path"],
        version=current_version + 1,
        enabled=True,
        definition=defn,
        approval_fingerprint=validated["approval_fingerprint"],
        triggers=validated["triggers"],
        runner_pools=validated["runner_pools"],
        max_permissions=validated["max_permissions"],
        author=actor.user,
    )
    admission.invalidate_pending(
        repo, path=policy.path, exclude_policy_id=policy.pk, reason="policy_superseded"
    )
    schedule_cfg = (validated.get("trigger_configs") or {}).get("schedule")
    if schedule_cfg:
        from . import events as actions_events

        actions_events.sync_policy_schedules(policy, schedule_cfg)
    log(repo, actor.user, "Approve Actions policy", f"{policy.path} v{policy.version}")
    return serialize_policy(policy, include_pins=True)


def disable(repo, actor, policy_id):
    """Disable the current enabled ActionPolicy by appending version + 1 with enabled=False."""
    ensure_unrestricted_owner(actor, repo)
    policy = lookup(repo, policy_id)
    current = latest_for_path(repo, policy.path)
    if current is None or current.pk != policy.pk:
        raise policy_changed()
    if not policy.enabled:
        raise policy_disabled()
    disabled = ActionPolicy.objects.create(
        repo=repo,
        path=policy.path,
        version=policy.version + 1,
        enabled=False,
        definition=policy.definition,
        approval_fingerprint=policy.approval_fingerprint,
        triggers=policy.triggers,
        runner_pools=policy.runner_pools,
        max_permissions=policy.max_permissions,
        author=actor.user,
    )
    admission.invalidate_pending(repo, path=policy.path, reason="policy_disabled")
    log(repo, actor.user, "Disable Actions policy", f"{disabled.path} v{disabled.version}")
    return serialize_policy(disabled, include_pins=True)
