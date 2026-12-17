"""Resolve approved actions once per workflow, then scope child references to each job."""

from ..errors import Problem
from . import bundles


class ActionResolver:
    def __init__(self, validated):
        references = validated.get("action_references") or {}
        self.local = {}
        for dep in validated.get("local_dependencies") or []:
            if dep.get("kind") == "local_action":
                path = dep["file"].rpartition("/")[0]
                self.local[path] = (dep.get("content_tree_sha256"), references.get(dep["file"], []))
        self.pins = {
            pin["ref"]: pin for pin in validated.get("pins") or [] if pin.get("commit")
        }
        self.descriptors = {}

    def resolve(self, uses):
        if uses not in self.descriptors:
            self.descriptors[uses] = self._resolve(uses)
        return self.descriptors[uses]

    def _resolve(self, uses):
        parsed = bundles.parse_action_ref(uses)
        if parsed["kind"] == "docker":
            raise Problem(
                400, "actions_docker_unsupported_m4", "Docker container actions start in M5."
            )
        if parsed["kind"] == "local":
            path = parsed["path"]
            digest, _ = self.local.get(path, (None, ()))
            if not digest:
                raise Problem(
                    409,
                    "actions_local_unapproved",
                    f"Local action ./{path} has no approved content digest.",
                )
            return {
                "uses": uses,
                "action_kind": "local",
                "local_path": path,
                "expected_content_sha256": digest,
            }

        approved = self.pins.get(uses, {})
        resolved = bundles.resolve_remote_action(
            uses,
            expected_commit=approved.get("commit"),
            expected_digest=approved.get("content_sha256"),
        )
        if not approved.get("content_sha256"):
            raise Problem(
                409,
                "actions_bundle_unapproved",
                f"Remote action {uses!r} has no approved bundle digest.",
            )
        return {"uses": uses, "action_kind": "remote", "resolved_action": resolved}

    def children_for_job(self, steps):
        pending = [step["local_path"] for step in steps if step.get("action_kind") == "local"]
        children = {}
        while pending:
            path = pending.pop()
            _, references = self.local[path]
            if not references or path in children:
                continue
            direct = {ref: self.resolve(ref) for ref in references}
            children[path] = direct
            pending.extend(
                child["local_path"] for child in direct.values() if child["action_kind"] == "local"
            )
        return children
