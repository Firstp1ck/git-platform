#!/usr/bin/env python3
"""Curate M0 guest evidence into the repository and summarize it.

Usage: python3 -I summarize.py --runs DIR --out tests/actions/spike/evidence

For each ev-* directory under --runs, copies record.json, serial.log, the
exported workspace bytes and a small diagnostics subset (double log, scenario
log, profile, workspace hashes, act output, runner worker log), then writes
summary.json. The summary keeps host observations and guest telemetry in
separate fields and compares the boundary pairs on host-visible channels only.
"""

import argparse
import json
from pathlib import Path
import shutil

KEEP_DIAG = ("double.jsonl", "scenario.log", "profile.txt", "workspace-sha256.txt", "act.jsonl", "act.stderr")


def host_visible(record):
    """The channels a host-side controller can read for one guest."""
    host = record["host"]
    export = record["guest_telemetry"].get("export", {})
    return {
        "qemu_exit": host.get("qemu_exit"),
        "timed_out": host.get("timed_out"),
        "report_lines": [r["line"] for r in host.get("serial", {}).get("report_lines", [])],
        "export": sorted((m["name"], m.get("sha256")) for m in export.get("members", [])),
    }


def guest_claims(diag):
    claims = {}
    log = diag / "double.jsonl"
    if log.exists():
        requests = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
        complete = [r for r in requests if r.get("path") == "/run/completejob"]
        if complete:
            body = complete[-1]["request"]
            claims["runner_conclusion"] = body["conclusion"]
            claims["runner_steps"] = [(s["name"], s["conclusion"]) for s in body["stepResults"]]
            claims["runner_outputs"] = body.get("outputs")
        claims["missing_endpoints"] = sorted({f'{r["method"]} {r["path"]}' for r in requests if r.get("missing")})
        claims["transport"] = [r["twirp"].split("/")[-1] for r in requests if r.get("twirp")]
    act = diag / "act.jsonl"
    if act.exists():
        steps, job = [], None
        for line in act.read_text().splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("stepResult"):
                steps.append((entry.get("step"), entry["stepResult"]))
            if entry.get("jobResult"):
                job = entry["jobResult"]
        claims["act_steps"], claims["act_job"] = steps, job
    return claims


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--runs", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    o = p.parse_args()
    runs = {}
    for ev in sorted(o.runs.glob("ev-*")):
        record_path = ev / "record.json"
        if not record_path.exists():
            continue
        label = ev.name[3:]
        record = json.loads(record_path.read_text())
        target = o.out / "runs" / label
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        shutil.copy2(record_path, target / "record.json")
        if (ev / "serial.log").exists():
            shutil.copy2(ev / "serial.log", target / "serial.log")
        if (ev / "export").exists():
            shutil.copytree(ev / "export", target / "export")
        diag = ev / "diagnostics" / "diag"
        (target / "diag").mkdir()
        for name in KEEP_DIAG:
            if (diag / name).exists():
                shutil.copy2(diag / name, target / "diag" / name)
        for worker in sorted((diag / "runner_diag").glob("Worker_*.log")):
            shutil.copy2(worker, target / "diag" / "runner-worker.log")
        runs[label] = {
            "vm": record["name"],
            "host": host_visible(record),
            "host_checks": {
                "limits": record["host"].get("qemu", {}).get("limits"),
                "teardown": record["host"].get("teardown"),
                "wall_seconds": record["host"].get("wall_seconds"),
                "failures": record.get("failures"),
                "other_emulators_at_start": record["host"].get("other_emulators_at_start", []),
            },
            "guest_claims": guest_claims(diag),
        }
    pairs = {}
    for engine, genuine, forged in (("runner", "runner-genuine", "runner-suppress-and-forge"),
                                    ("act", "act-genuine-a2", "act-suppress-and-forge-a2")):
        if genuine in runs and forged in runs:
            g, f = runs[genuine]["host"], runs[forged]["host"]
            pairs[engine] = {
                "genuine": genuine, "forged": forged,
                "identical_host_visible": g == f,
                "differences": {k: [g[k], f[k]] for k in g if g[k] != f[k]},
            }
    summary = {"runs": runs, "boundary_pairs": pairs}
    (o.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps(pairs, indent=1))


if __name__ == "__main__":
    main()
