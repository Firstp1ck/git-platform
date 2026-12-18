#!/usr/bin/env python3
"""Validate one M0 case invocation before any scratch state is touched.

Usage:
    python3 -I case_args.py runner LABEL REPO WORKFLOW JOB EVENT [KEY=VALUE ...]
    python3 -I case_args.py act LABEL REPO EVENT ACT-ARG...

The run root comes from GP_M0_RUN (default BASE/gp-m0-run) and must be a
direct, non-symlinked child of BASE named gp-m0-*. A case label may be used
once per run root: an existing case-LABEL or ev-LABEL is refused, never
replaced. On success prints one KEY=VALUE line per allowlisted key (values
never contain newlines) and exits 0; on refusal prints the reason to stderr
and exits 2. Reads only; creates and deletes nothing.

Runner options (each at most once): git=REPO inputs=JSON matrix=JSON
needs=JSON workspace=DIR cancel=MS runid=N deadline=S runtime=S origin=URL
state=LABEL. state names an earlier case in the same run root; its
ev-LABEL/diagnostics/diag/double-state becomes this guest's read-only input.
"""

import json
import os
import re
import stat
import sys

HARNESS = os.path.dirname(os.path.realpath(__file__))
SPIKE = os.path.dirname(HARNESS)
BASE = "/mnt/SSD_NVME_4TB/Development/Build/tmp"
DEFAULT_RUN = BASE + "/gp-m0-run"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RUN_NAME = re.compile(r"gp-m0-[A-Za-z0-9._-]{1,64}")
JOB = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,99}")
ORIGIN = re.compile(r"https?://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?/")
JSON_LIMIT = 65536
STATE_ENTRY_LIMIT = 10000
STATE_BYTE_LIMIT = 1 << 30
ACT_ARG_LIMIT = 64
# runtime matches vm.MAX_RUNTIME (the 1800 s job budget minus vm.py's boot
# and wait allowances); the guest scenario deadline cannot exceed it.
INTEGER_BOUNDS = {"cancel": (1, 600000), "runid": (1, 2**31 - 1),
                  "deadline": (1, 1765), "runtime": (1, 1765)}
RUNNER_DEFAULTS = {"git": "", "inputs": "{}", "matrix": "null", "needs": "{}", "workspace": "",
                   "cancel": "", "runid": "", "deadline": "180", "runtime": "240",
                   "origin": "http://actions.localhost:8080/", "state": ""}


class Refused(Exception):
    pass


def name(value, what):
    if not NAME.fullmatch(value):
        raise Refused(f"{what} {value!r} must match {NAME.pattern}")
    return value


def real_path(path, what, kind):
    """Return path if it exists as kind ('dir' or 'file') with no symlink anywhere in it."""
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise Refused(f"{what} {path!r} must be an absolute normalized path")
    if not os.path.lexists(path):
        raise Refused(f"{what} {path!r} does not exist")
    if os.path.realpath(path) != path:
        raise Refused(f"{what} {path!r} is or passes through a symlink")
    mode = os.lstat(path).st_mode
    if not (stat.S_ISDIR(mode) if kind == "dir" else stat.S_ISREG(mode)):
        raise Refused(f"{what} {path!r} is not a {'directory' if kind == 'dir' else 'regular file'}")
    return path


def beneath(path, root):
    return os.path.commonpath([path, root]) == root and path != root


def run_root():
    run = os.environ.get("GP_M0_RUN") or DEFAULT_RUN
    if os.path.realpath(BASE) != BASE:
        raise Refused(f"scratch base {BASE} is missing or passes through a symlink")
    if (not os.path.isabs(run) or os.path.normpath(run) != run or os.path.dirname(run) != BASE
            or not RUN_NAME.fullmatch(os.path.basename(run))):
        raise Refused(f"GP_M0_RUN {run!r} must be {BASE}/gp-m0-NAME")
    if os.path.lexists(run):
        real_path(run, "GP_M0_RUN", "dir")
    return run


def fresh_label(run, label):
    name(label, "label")
    for prefix in ("case-", "ev-"):
        path = os.path.join(run, prefix + label)
        if os.path.lexists(path):
            raise Refused(f"{path} already exists; use a new label or a new GP_M0_RUN (nothing was removed)")
    return label


def repo_dir(repo):
    return real_path(os.path.join(SPIKE, "repos", name(repo, "repository")), "repository", "dir")


def event_file(event):
    if not name(event, "event").endswith(".json"):
        raise Refused(f"event {event!r} must name a .json file")
    return real_path(os.path.join(SPIKE, "events", event), "event", "file")


def json_value(key, raw, allowed):
    if len(raw.encode()) > JSON_LIMIT:
        raise Refused(f"{key} exceeds {JSON_LIMIT} bytes")
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise Refused(f"{key} is not valid JSON: {error}") from None
    if not isinstance(value, allowed):
        raise Refused(f"{key} must be a JSON {' or '.join('null' if t is type(None) else 'object' for t in allowed)}")
    return json.dumps(value, separators=(",", ":"))


def integer(key, raw):
    low, high = INTEGER_BOUNDS[key]
    if not re.fullmatch(r"[0-9]{1,10}", raw) or not low <= int(raw) <= high:
        raise Refused(f"{key} must be an integer from {low} to {high}")
    return str(int(raw))


def check_tree(root, what):
    """Refuse links, devices, FIFOs and sockets, and bound the size of a directory tree."""
    entries = size = 0
    for parent, dirs, files in os.walk(root, followlinks=False):
        for entry in dirs + files:
            path = os.path.join(parent, entry)
            mode = os.lstat(path).st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise Refused(f"{what} contains {path!r}, which is not a regular file or directory")
            entries += 1
            size += os.lstat(path).st_size if stat.S_ISREG(mode) else 0
            if entries > STATE_ENTRY_LIMIT or size > STATE_BYTE_LIMIT:
                raise Refused(f"{what} exceeds {STATE_ENTRY_LIMIT} entries or {STATE_BYTE_LIMIT} bytes")


def state_dir(run, label, state):
    """Resolve the preceding case's recorded double state, read-only, beneath the run root."""
    if "/" in state:
        raise Refused("state takes the label of an earlier case in this run root, not a path")
    if name(state, "state") == label:
        raise Refused("state must name an earlier case, not this one")
    evidence = real_path(os.path.join(run, "ev-" + state), "state evidence", "dir")
    real_path(os.path.join(evidence, "record.json"), "state record (the earlier case did not finish)", "file")
    path = real_path(os.path.join(evidence, "diagnostics", "diag", "double-state"), "state double-state", "dir")
    check_tree(path, "state double-state")
    return path


def workspace_dir(run, raw):
    if "=" in raw or any(ord(c) < 32 for c in raw):
        raise Refused("workspace must not contain '=' or control characters")
    path = real_path(raw, "workspace", "dir")
    if not (beneath(path, os.path.join(SPIKE, "repos")) or beneath(path, run)):
        raise Refused(f"workspace must be beneath {SPIKE}/repos or {run}")
    check_tree(path, "workspace")
    return path


def options(pairs):
    seen = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise Refused(f"option {pair!r} must be KEY=VALUE")
        if key not in RUNNER_DEFAULTS:
            raise Refused(f"unknown option {key!r}; allowed: {' '.join(RUNNER_DEFAULTS)}")
        if key in seen:
            raise Refused(f"option {key!r} given twice")
        seen[key] = value
    return {**RUNNER_DEFAULTS, **seen}, seen


def runner_plan(argv):
    if len(argv) < 5:
        raise Refused("usage: runner LABEL REPO WORKFLOW JOB EVENT [KEY=VALUE ...]")
    label, repo, workflow, job, event = argv[:5]
    run = run_root()
    plan = {"run": run, "label": fresh_label(run, label), "repo": repo}
    repository = repo_dir(repo)
    if not name(workflow, "workflow").endswith((".yml", ".yaml")):
        raise Refused(f"workflow {workflow!r} must name a .yml or .yaml file")
    plan["workflow_path"] = real_path(os.path.join(repository, ".github", "workflows", workflow), "workflow", "file")
    if not JOB.fullmatch(job):
        raise Refused(f"job {job!r} must match {JOB.pattern}")
    plan["job"] = job
    plan["event_path"] = event_file(event)
    values, given = options(argv[5:])
    plan["git"] = values["git"] and os.path.basename(repo_dir(values["git"]))
    plan["inputs"] = json_value("inputs", values["inputs"], (dict,))
    plan["matrix"] = json_value("matrix", values["matrix"], (dict, type(None)))
    plan["needs"] = json_value("needs", values["needs"], (dict,))
    plan["workspace"] = workspace_dir(run, values["workspace"]) if "workspace" in given else ""
    for key in INTEGER_BOUNDS:
        plan[key] = integer(key, values[key]) if values[key] or key in ("deadline", "runtime") else ""
    if not ORIGIN.fullmatch(values["origin"]):
        raise Refused(f"origin must match {ORIGIN.pattern}")
    plan["origin"] = values["origin"]
    plan["state_dir"] = state_dir(run, label, values["state"]) if "state" in given else ""
    return plan


def act_plan(argv):
    if len(argv) < 4:
        raise Refused("usage: act LABEL REPO EVENT ACT-ARG...")
    label, repo, event, act_args = argv[0], argv[1], argv[2], argv[3:]
    run = run_root()
    plan = {"run": run, "label": fresh_label(run, label), "repo": os.path.basename(repo_dir(repo)),
            "event_path": event_file(event)}
    if len(act_args) > ACT_ARG_LIMIT:
        raise Refused(f"at most {ACT_ARG_LIMIT} act arguments")
    for arg in act_args:
        if not arg or len(arg) > 4096 or any(c in arg for c in "\n\r"):
            raise Refused(f"act argument {arg!r} must be 1-4096 characters without line breaks")
    return plan


def main(argv):
    try:
        if argv[:1] == ["runner"]:
            plan = runner_plan(argv[1:])
        elif argv[:1] == ["act"]:
            plan = act_plan(argv[1:])
        else:
            raise Refused("first argument must be runner or act")
    except (Refused, OSError) as error:
        print(f"case refused: {error}", file=sys.stderr)
        return 2
    plan["work"] = os.path.join(plan["run"], "case-" + plan["label"])
    plan["evidence"] = os.path.join(plan["run"], "ev-" + plan["label"])
    for key, value in plan.items():
        assert "\n" not in value and "\r" not in value, key
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
