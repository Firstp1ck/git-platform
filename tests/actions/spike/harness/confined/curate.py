"""Curate the private clean-trial records into a small Git record.

Reads every NN-CASE run directory of the fixed ledger in start order,
re-runs the validator on host-record.json, channel.bin and run.key, and
writes one JSON file with the verdicts, host gate facts, digests and the
sanitized per-step provenance (validate.step_facts). Only whitelisted
fields are copied: no keys, logs, console output, launcher status, stderr,
build telemetry, VM names or host paths. The finished document is scanned
and refused if it still contains a private path or a run key.

Host records older than the clean format are refused, so the exploratory
13 December records cannot be curated by this revision.

Task counts come from cgroup counters, a periodic sampler and one
synchronous sample per step. Sampling may miss short-lived processes; only
pids.peak and pids.events are complete.

all_pass says that every collected run matches its expectation.
trial_complete says more: all five starts were used in the authorized
order, each has a durable ledger outcome with verified teardown, no host
error and a passing validator that agrees with the re-run verdict. The
exit status is 0 only for a complete trial.

  python3 -IB curate.py OUT.json --commit SHA [--ledger DIR]
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clean  # noqa: E402
import ledger  # noqa: E402
import records  # noqa: E402
import validate  # noqa: E402

PRIVATE = re.compile(r"/mnt/SSD|/home/|/run/user/|Development/")
SAMPLER_NOTE = ("sampled_max is read every 0.1 s and once synchronously in each step from cgroup counters, and may "
                "miss short-lived processes; pids.peak and pids.events.max are the complete kernel counters")


class CurateRefusal(RuntimeError):
    pass


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pick(source, keys):
    source = source if isinstance(source, dict) else {}
    return {k: source.get(k) for k in keys}


def curate_run(run_dir, case):
    host = json.loads((run_dir / "host-record.json").read_text())
    if host.get("format") != clean.HOST_RECORD_FORMAT:
        raise CurateRefusal(f"{run_dir.name}: host record format {host.get('format')!r} is not "
                            f"{clean.HOST_RECORD_FORMAT!r}")
    channel = (run_dir / "channel.bin").read_bytes() if (run_dir / "channel.bin").exists() else b""
    key = bytes.fromhex((run_dir / "run.key").read_text().strip())
    verdict = validate.validate(host, channel, key, case)
    recs, problems = records.verify(channel, key, host["run_id"]) if channel else ([], [])
    checks = host.get("checks") or {}
    out = {
        "start": run_dir.name, "case": case,
        "verdict": pick(verdict, ("job_result", "reasons", "expected_job_result", "expected_reasons", "passes")),
        "host": {
            "permit": pick(host.get("permit"), ("verified", "cont_sent", "cont_ack", "refused")),
            "cgroup": (checks.get("host_cgroup") or {}).get("values"),
            "parent_io_limits": (checks.get("host_parent_io") or {}).get("limits"),
            "gate_pass": {k: v.get("pass") for k, v in checks.items() if isinstance(v, dict) and "pass" in v},
            "serial_before_permit": checks.get("serial_before_permit"),
            "qemu_exit": host.get("qemu_exit"), "timed_out": host.get("timed_out"),
            "watchdog": pick(host.get("watchdog"), ("tripped", "reason")),
            "guest_wall_seconds": host.get("guest_wall_seconds"),
            "teardown": {k: v for k, v in (host.get("teardown") or {}).items() if isinstance(v, bool)},
            "host_error_count": len(host.get("host_errors") or []) if host.get("host_errors") is not None else None,
            "inputs": pick(host.get("inputs"), ("spec_sha256", "manifest_sha256", "variants", "iso")),
            "seed_inputs": (host.get("seed") or {}).get("inputs"),
            "plan_sha256": (host.get("seed") or {}).get("plan_sha256"),
            "steps": (host.get("seed") or {}).get("steps"),
        },
        "channel": {"bytes": len(channel), "sha256": hashlib.sha256(channel).hexdigest(),
                    "records": len(recs), "verify_problems": problems},
        "host_record_sha256": digest(run_dir / "host-record.json"),
        "step_facts": verdict["observed"].get("step_facts"),
        "outcomes": verdict["observed"].get("steps"),
    }
    by_kind = {}
    for r in recs:
        by_kind.setdefault(r["kind"], []).append(r)
    if by_kind.get("start"):
        out["guest"] = pick(by_kind["start"][0], ("kernel", *validate.SEED_INPUTS, "plan_sha256", "spec_sha256"))
    out["confinement"] = {
        r.get("step"): {**pick(r.get("confinement"), ("uid_map", "ns_differs", "net_is_holder", "pid_ns_shared",
                                                       "cgroup", "no_new_privs", "outer_uid", "dev", "seccomp")),
                        "exe_match": r.get("exe_match"),
                        "mount_points": [m.get("point") for m in (r.get("confinement") or {}).get("mounts") or []]}
        for r in by_kind.get("step_exec", [])}
    out["broker"] = [pick(r, ("step", "op", "decision", "reason", "result", "tag", "name", "image_id",
                              "run_cgroups", "run_cgroups_under_job")) for r in by_kind.get("broker", [])]
    out["services"] = [pick(r, ("name", "checked_after", "inspect_rc", "container_id", "running", "user",
                                "privileged", "network_mode", "readonly_rootfs", "cap_drop", "cgroup_parent",
                                "outer_uid", "http_status", "body_sha256", "body_bytes", "fetch_rc"))
                       for r in by_kind.get("service", [])]
    out["limits"] = {r.get("step"): {"job": pick(r.get("job"), ("pids.max", "pids.peak", "pids.events.max",
                                                                "memory.max", "memory.swap.max")),
                                     "sampled_max": r.get("sampled_max"),
                                     "events_max_before": r.get("events_max_before")}
                     for r in by_kind.get("limits", [])}
    if by_kind.get("teardown"):
        out["guest_teardown"] = pick(by_kind["teardown"][-1], (
            "containers_left", "docker_rm_rc", "docker_stop_rc", "job_pids_current", "steps_cgroups_left",
            "broker_joined", "sampler_joined", "complete", "seconds", "budget_seconds"))
        out["guest_teardown"]["error_count"] = len(by_kind["teardown"][-1].get("errors") or [])
    return out, key


def check_private(doc, keys):
    """Refuse a document that still names a private path or contains a run key."""
    text = json.dumps(doc, sort_keys=True)
    found = PRIVATE.search(text)
    if found:
        raise CurateRefusal(f"curated record contains a private path near {found.group(0)!r}")
    for key in keys:
        if key.hex() in text:
            raise CurateRefusal("curated record contains a run key")


def curate(root, commit):
    spec = clean.load_spec()
    state = ledger.read_state(root, spec, clean.SPEC_SHA256)
    runs, keys, durable = [], [], []
    for doc in state["reserved"]:
        name = f"{doc['index']:02d}-{doc['case']}"
        run, key = curate_run(root / name, doc["case"])
        recorded = state["outcomes"].get(doc["index"])
        outcome = recorded or {}
        run["ledger_outcome"] = pick(outcome, ("teardown_verified", "validator_passes", "job_result"))
        run["ledger_outcome"]["recorded"] = recorded is not None
        run["ledger_outcome"]["host_error_count"] = len(outcome.get("host_errors") or []) \
            if outcome.get("host_errors") is not None else None
        durable.append(recorded is not None and outcome.get("teardown_verified") is True
                       and outcome.get("host_errors") == [] and outcome.get("validator_passes") is True
                       and outcome.get("job_result") == run["verdict"]["job_result"])
        runs.append(run)
        keys.append(key)
    all_pass = bool(runs) and all(r["verdict"]["passes"] for r in runs)
    complete = (all_pass and [r["case"] for r in runs] == spec["order"] and len(runs) == spec["start_cap"]
                and all(durable))
    out = {"format": "confined.trial-evidence 2", "authorization": spec["authorization"],
           "spec_sha256": clean.SPEC_SHA256, "harness_commit": commit, "starts_used": len(runs),
           "start_cap": spec["start_cap"],
           "classification": "host facts are independent; channel records are supervisor-signed with a per-run key "
                             "kept privately; workload output, logs and the console port are not copied",
           "sampler": SAMPLER_NOTE,
           "all_pass": all_pass, "trial_complete": complete, "runs": runs}
    check_private(out, keys)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--ledger", type=Path, default=ledger.LEDGER_DIR,
                        help="read-only input; defaults to the fixed clean-trial ledger")
    options = parser.parse_args(argv)
    doc = curate(options.ledger, options.commit)
    options.out.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    print(json.dumps({"all_pass": doc["all_pass"], "trial_complete": doc["trial_complete"],
                      "runs": [(r["start"], r["verdict"]["job_result"], r["verdict"]["passes"]) for r in doc["runs"]]}))
    return 0 if doc["trial_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
