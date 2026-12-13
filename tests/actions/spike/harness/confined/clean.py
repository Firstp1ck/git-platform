"""Clean-trial inputs: pinned specification, frozen manifest and job plans.

The clean trial of 14 December uses the frozen fixture unchanged, except
that K3 runs the benign r1 variant recorded in clean-20261214/spec.json.
This module is the single owner of that rule. host.py uses it to build the
seed and validate.py uses it to recompute what the host and guest must
report, so the two can never disagree about the plan.

verify_inputs() raises InputsError unless the spec has its pinned digest,
every manifest file matches, the fixture holds exactly the manifest's file
set and the variant script matches its pin.
"""

import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
FIXTURE = HERE / "fixture"
CLEAN = HERE / "clean-20261214"
SPEC_PATH = CLEAN / "spec.json"
# Pinned when the harness corrections were written; spec.json was committed first.
SPEC_SHA256 = "99c9d23ea14981c63a233e2345eaa70a589913478213326be4bf11359e64d93a"
DEFAULT_SHELL = ["/usr/bin/bash", "--noprofile", "--norc", "-eo", "pipefail"]
HOST_RECORD_FORMAT = "confined.host-record 2"


class InputsError(RuntimeError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_spec():
    actual = sha256_file(SPEC_PATH)
    if actual != SPEC_SHA256:
        raise InputsError(f"clean spec digest {actual} is not the pinned {SPEC_SHA256}")
    return json.loads(SPEC_PATH.read_text())


def verify_inputs():
    """Check every frozen and supplemental pin; return a facts dict for the host record."""
    spec = load_spec()
    base = spec["base_manifest"]
    manifest_path = ROOT / base["path"]
    if sha256_file(manifest_path) != base["sha256"]:
        raise InputsError("frozen manifest digest differs from the clean spec")
    manifest = json.loads(manifest_path.read_text())
    bad = [rel for rel, digest in sorted(manifest["files"].items())
           if not (ROOT / rel).is_file() or sha256_file(ROOT / rel) != digest]
    if bad:
        raise InputsError("frozen fixture files differ: " + ", ".join(bad))
    on_disk = {str(p.relative_to(ROOT)) for p in FIXTURE.rglob("*") if p.is_file() or p.is_symlink()}
    if on_disk != set(manifest["files"]):
        raise InputsError("fixture file set differs from the manifest: "
                          + ", ".join(sorted(on_disk ^ set(manifest["files"]))))
    variants = {}
    for case_id, variant in sorted(spec["variants"].items()):
        for sid, step in sorted(variant["replace_steps"].items()):
            path = ROOT / step["path"]
            if path.parent != CLEAN / "steps" or path.name != step["script"]:
                raise InputsError(f"variant path for {case_id} {sid} is outside clean-20261214/steps")
            if sha256_file(path) != step["sha256"]:
                raise InputsError(f"variant script {step['script']} differs from its pin")
            variants[f"{case_id}/{sid}"] = step["sha256"]
    return {"spec_sha256": SPEC_SHA256, "manifest_sha256": base["sha256"],
            "manifest_files": len(manifest["files"]), "variants": variants}


def load_cases():
    return json.loads((FIXTURE / "cases.json").read_text())


def load_profile():
    return json.loads((FIXTURE / "profile.json").read_text())


def case_plan(case_id, spec=None, cases=None):
    """Return the authorized plan steps for a case with clean-trial variants applied.

    Each step is a dict with id, script, the script's path and digest, and
    the frozen per-step options.
    """
    spec = spec or load_spec()
    cases = cases or load_cases()
    replace = spec["variants"].get(case_id, {}).get("replace_steps", {})
    steps = []
    for step in cases["cases"][case_id]["plan"]:
        step = dict(step)
        if step["id"] in replace:
            variant = replace[step["id"]]
            if step["script"] != variant["historical_script"]:
                raise InputsError(f"variant for {case_id} {step['id']} does not replace the frozen script")
            step["script"] = variant["script"]
            path, digest = ROOT / variant["path"], variant["sha256"]
        else:
            path = FIXTURE / "steps" / step["script"]
            digest = None
        step["_path"] = path
        step["sha256"] = digest or sha256_file(path)
        steps.append(step)
    return steps


def step_argv(step):
    """The exact argv the supervisor must exec for a plan step."""
    script = "/gp/steps/" + step["script"]
    shell = step.get("shell")
    return [shell, script] if shell else [*DEFAULT_SHELL, script]


def plan_document(case_id, run_id, packages, spec=None, cases=None, profile=None):
    """The plan.json object the host writes to the seed for one run."""
    spec = spec or load_spec()
    cases = cases or load_cases()
    profile = profile or load_profile()
    plan = case_plan(case_id, spec, cases)
    by_id = {step["id"]: step for step in plan}
    launch = []
    for sid in cases["cases"][case_id]["supervisor_launch"]:
        step = {k: v for k, v in by_id[sid].items() if not k.startswith("_")}
        step["argv"] = step_argv(step)
        launch.append(step)
    budgets = profile["budgets"]
    return {"run_id": run_id, "case": case_id, "authorization": spec["authorization"],
            "spec_sha256": SPEC_SHA256, "packages": packages, "steps": launch,
            "setup_seconds": budgets["setup_seconds"], "cleanup_seconds": budgets["cleanup_seconds"],
            "job_wall_seconds": budgets["job_wall_seconds"], "logs_bytes": budgets["logs_bytes"],
            "step_timeout_seconds": budgets["step_default_timeout_seconds"],
            "cancel_grace_seconds": budgets["cancel_grace_seconds"]}


def plan_bytes(document):
    return (json.dumps(document, indent=1, sort_keys=True) + "\n").encode()


def seed_package_name(path):
    return Path(path).name.replace(":", "_")


def seed_packages(pins=None):
    pins = pins or json.loads((FIXTURE / "pins.json").read_text())
    return {seed_package_name(rel): digest for rel, digest in sorted(pins["guest_packages"].items())}
