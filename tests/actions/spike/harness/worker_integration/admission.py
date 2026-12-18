"""Second admission gate over the compiled Worker job message.

admission.mjs (read-only, shared with M0) already refuses workflow keys the
experiment cannot enforce before runner-job.mjs compiles anything. This gate
checks the compiled message the Worker will actually receive, because the
handlers the protected launch path does not cover must be refused before the
Worker sees them, not discovered when a raw docker or plugin path starts:

* any message type other than RunnerJobRequest (service management,
  refresh or update messages);
* a job container or service containers (ContainerOperationProvider);
* docker:// steps and local actions that use docker (ContainerActionHandler);
* plugin steps (RunnerPluginManager);
* hashFiles anywhere, because HashFilesFunction starts node inside the
  Worker instead of through a step handler;
* runner job or container hooks named in any environment mapping;
* a shell other than bash, in workflow steps and in local composite steps;
* a remote action without a reviewed pin.

The local action check reads action.yml text with narrow patterns instead of
a YAML parser, which the stock guest Python lacks; it can only refuse more,
never admit something admission.mjs refused.
"""

import json
import os
import re

HOOK_KEYS = ("ACTIONS_RUNNER_HOOK_JOB_STARTED", "ACTIONS_RUNNER_HOOK_JOB_COMPLETED",
             "ACTIONS_RUNNER_CONTAINER_HOOKS", "ACTIONS_RUNNER_REQUIRE_JOB_CONTAINER")
ALLOWED_SHELLS = {None, "bash"}
ALLOWED_LOCAL_USING = {"composite", "node24", "node20"}


def _strings(value):
    """Every string inside a decoded template token tree."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _input(step, name):
    for pair in (step.get("inputs") or {}).get("map", []) or []:
        key = pair.get("Key")
        key = key.get("lit") if isinstance(key, dict) else key
        if key == name:
            value = pair.get("Value")
            return value.get("lit") if isinstance(value, dict) and "lit" in value else value
    return None


def scan(message, repo_dir, pinned_actions):
    """Return the list of refusals; empty means admitted.

    pinned_actions is a set of "owner/repo@ref" strings the experiment
    reviewed. repo_dir is the checked-in fixture repository the local
    actions come from.
    """
    refusals = []

    def refuse(where, reason):
        refusals.append({"where": where, "reason": reason})

    if message.get("messageType") != "RunnerJobRequest":
        refuse("messageType", "message_type_unsupported")
    resources = message.get("resources") or {}
    if resources.get("containers"):
        refuse("resources.containers", "container_resources")
    if message.get("jobContainer"):
        refuse("jobContainer", "container_job")
    if message.get("jobServiceContainers"):
        refuse("jobServiceContainers", "service_containers")
    for text in _strings(message):
        if re.search(r"hashFiles\s*\(", text, re.IGNORECASE):
            refuse("expression", "hash_files")
            break
    for text in _strings([message.get("environmentVariables"), [s.get("environment") for s in message.get("steps", [])]]):
        if text in HOOK_KEYS:
            refuse("environment", "runner_hook")
    for index, step in enumerate(message.get("steps", [])):
        where = f"steps[{index}]"
        ref = step.get("reference") or {}
        kind = ref.get("type")
        if step.get("type") != "action":
            refuse(where, "step_type_unsupported")
        if kind == "script":
            shell = _input(step, "shell")
            if shell not in ALLOWED_SHELLS:
                refuse(where, f"shell_unsupported:{shell}")
        elif kind == "repository" and ref.get("repositoryType") == "self":
            refusals += [dict(r, where=f"{where}:{r['where']}") for r in local_action(repo_dir, ref.get("path", ""))]
        elif kind == "repository" and ref.get("repositoryType") == "GitHub":
            name = f"{ref.get('name')}@{ref.get('ref')}"
            if name not in pinned_actions or ref.get("path"):
                refuse(where, f"action_not_pinned:{name}")
        elif kind == "containerRegistry":
            refuse(where, "docker_action")
        elif kind == "plugin":
            refuse(where, "plugin_step")
        else:
            refuse(where, f"reference_unsupported:{kind}")
    return refusals


def local_action(repo_dir, path):
    refusals = []
    rel = os.path.normpath(path)
    if not path.startswith("./") or rel.startswith("..") or os.path.isabs(rel):
        return [{"where": path, "reason": "local_action_path"}]
    base = os.path.join(repo_dir, rel)
    for name in ("action.yml", "action.yaml"):
        file = os.path.join(base, name)
        if os.path.isfile(file) and not os.path.islink(file):
            with open(file, encoding="utf-8") as handle:
                text = handle.read()
            break
    else:
        return [{"where": path, "reason": "local_action_missing"}]
    using = re.findall(r"^\s*using:\s*['\"]?([A-Za-z0-9-]+)", text, re.MULTILINE)
    if len(using) != 1 or using[0] not in ALLOWED_LOCAL_USING:
        refusals.append({"where": path, "reason": f"local_action_using:{','.join(using) or 'none'}"})
    for shell in re.findall(r"^\s*-?\s*shell:\s*['\"]?([^\s'\"#]+)", text, re.MULTILINE):
        if shell != "bash":
            refusals.append({"where": path, "reason": f"shell_unsupported:{shell}"})
    if re.search(r"^\s*-?\s*uses:", text, re.MULTILINE):
        refusals.append({"where": path, "reason": "nested_uses_unsupported"})
    if re.search(r"^\s*(pre|pre-if):", text, re.MULTILINE):
        refusals.append({"where": path, "reason": "pre_step_unreviewed"})
    if re.search(r"hashFiles\s*\(", text, re.IGNORECASE):
        refusals.append({"where": path, "reason": "hash_files"})
    return refusals


def main(argv):
    with open(argv[1]) as handle:
        message = json.load(handle)
    pinned = set()
    if len(argv) > 3:
        with open(argv[3]) as handle:
            pinned = set(json.load(handle))
    refusals = scan(message, argv[2], pinned)
    print(json.dumps({"admitted": not refusals, "refusals": refusals}, indent=1))
    return 0 if not refusals else 3


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv))
