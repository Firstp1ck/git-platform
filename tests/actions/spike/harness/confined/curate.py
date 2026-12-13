"""Curate private confined-run evidence into a small Git record.

Reads host-record.json, channel.bin and run.key from each private run
directory, re-runs the validator, and writes one JSON file with verdicts,
host gate facts, digests and the measured values the cases depend on. Keys,
raw serial logs, VM names and host paths are never copied.

  python3 -IB curate.py PRIVATE_DIR OUT.json --commit SHA trial-K5 trial-K1 ...
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import records  # noqa: E402
import validate  # noqa: E402


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def curate_run(run_dir, label):
    case = label.split("-")[1]
    host = json.loads((run_dir / "host-record.json").read_text())
    channel = (run_dir / "channel.bin").read_bytes() if (run_dir / "channel.bin").exists() else b""
    key = bytes.fromhex((run_dir / "run.key").read_text().strip())
    verdict = validate.validate(host, channel, key, case)
    recs, problems = records.verify(channel, key, host["run_id"]) if channel else ([], [])
    checks = host["checks"]
    out = {
        "label": label, "case": case, "verdict": {k: verdict[k] for k in
                                                  ("job_result", "reasons", "expected_job_result", "passes")},
        "host": {
            "permit": host["permit"],
            "cgroup": checks.get("host_cgroup", {}).get("values"),
            "parent_io": checks.get("host_parent_io", {}).get("line"),
            "paused_answer_has_prelaunch": "paused (prelaunch)" in checks.get("qemu_paused", {}).get("answer", ""),
            "gate_pass": {k: v.get("pass") for k, v in checks.items() if isinstance(v, dict) and "pass" in v},
            "serial_before_permit": checks.get("serial_before_permit"),
            "qemu_exit": host.get("qemu_exit"), "guest_wall_seconds": host.get("guest_wall_seconds"),
            "teardown": {k: v for k, v in host.get("teardown", {}).items() if isinstance(v, bool)},
            "seed_inputs": host.get("seed", {}).get("inputs"),
        },
        "channel": {"bytes": len(channel), "sha256": hashlib.sha256(channel).hexdigest(),
                    "records": len(recs), "verify_problems": problems},
        "host_record_sha256": digest(run_dir / "host-record.json"),
        "observed": verdict["observed"],
    }
    by_kind = {}
    for r in recs:
        by_kind.setdefault(r["kind"], []).append(r)
    if by_kind.get("start"):
        start = by_kind["start"][0]
        out["guest"] = {k: start.get(k) for k in ("kernel", "supervisor_sha256", "policy_sha256", "records_sha256",
                                                  "gp_enter_sha256", "plan_sha256")}
    if by_kind.get("step_exec"):
        out["confinement"] = {r["step"]: {k: r["confinement"].get(k) for k in
                                          ("uid_map", "ns_differs", "net_is_holder", "pid_ns_shared", "cgroup",
                                           "no_new_privs", "outer_uid", "dev", "seccomp")}
                              | {"exe_match": r["exe_match"], "mount_points": [m["point"] for m in
                                                                              r["confinement"]["mounts"]]}
                              for r in by_kind["step_exec"]}
    for kind in ("step_wait", "step_launch_failed", "step_cleanup"):
        if by_kind.get(kind):
            out[kind] = [{k: v for k, v in r.items() if k not in ("sup", "run_id", "t", "seq", "kind")}
                         for r in by_kind[kind]]
    if by_kind.get("broker"):
        out["broker"] = [{k: r.get(k) for k in ("step", "op", "decision", "reason", "result", "tag", "name",
                                                 "run_cgroups", "run_cgroups_under_job")} for r in by_kind["broker"]]
    if by_kind.get("service"):
        out["services"] = [{k: v for k, v in r.items() if k not in ("sup", "run_id", "t", "seq", "kind")}
                           for r in by_kind["service"]]
    if by_kind.get("limits"):
        out["limits"] = {r["step"]: {"job": {k: r["job"].get(k) for k in
                                             ("pids.max", "pids.peak", "pids.events.max", "memory.max",
                                              "memory.swap.max", "memory.peak")},
                                     "sampled_max": r["sampled_max"], "events_max_before": r["events_max_before"]}
                         for r in by_kind["limits"]}
    if by_kind.get("teardown"):
        out["guest_teardown"] = {k: v for k, v in by_kind["teardown"][-1].items()
                                 if k not in ("sup", "run_id", "t", "seq", "kind")}
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("private", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("labels", nargs="+")
    options = parser.parse_args()
    runs = [curate_run(options.private / label, label) for label in options.labels]
    doc = {"format": "confined.trial-evidence 1", "harness_commit": options.commit,
           "classification": "host facts are independent; channel records are supervisor-signed with a per-run key "
                             "kept privately; workload output and the console port are telemetry and not copied",
           "all_pass": all(r["verdict"]["passes"] for r in runs), "runs": runs}
    options.out.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    print(json.dumps({"all_pass": doc["all_pass"], "runs": [(r["label"], r["verdict"]["job_result"],
                                                             r["verdict"]["passes"]) for r in runs]}))


if __name__ == "__main__":
    sys.exit(main())
