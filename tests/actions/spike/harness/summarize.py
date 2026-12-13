#!/usr/bin/env python3
"""Curate M0 guest evidence into a new directory and summarize it.

Usage (from the repository root, under t3-build):
  t3-build python3 -IB tests/actions/spike/harness/summarize.py \
      --runs Development/Build/tmp/gp-m0-run --out NEW_DIR

--runs is only read. Every ev-<label> directory under it must hold a
complete record.json written by vm.py; a missing, malformed or ambiguous
record stops the curation before anything is written. --out must not exist
and must not overlap --runs. The result is assembled in a sibling temporary
directory and renamed into place only after every run passed, so a failure
leaves no partial output and never touches existing files.

What is copied per run (a small fixed subset; serial.log and every *.log
stay in scratch because the repository ignores logs):
  record.json  the vm.py record with host paths normalized and the
               identities of unrelated emulators removed; the SHA-256 of the
               raw record is kept in summary.json for provenance
  export/...   every exported member, each checked against the hash the host
               computed when it extracted the export disk
  diag/...     KEEP_DIAG members, each checked against the diagnostics hashes

summary.json separates two sources. host_lifecycle holds facts the host
observed about the QEMU process (exit status, timeout, wall time, cgroup
limits, teardown, failures). guest_supplied holds bytes the guest wrote:
the serial report lines, the export members and the claims parsed from
diagnostics. The host computed the digests of those bytes, which proves
which bytes it read, not that the guest's content is true.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

# Isolated Python omits the script directory from its import path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from case_args import NAME as LABEL  # noqa: E402

KEEP_DIAG = ("double.jsonl", "profile.txt", "workspace-sha256.txt", "act.jsonl", "act.stderr")
# Six early runs were renamed after the fact to mark their attempt (ev-r1-1
# holds record label r1, ev-act-genuine-a1 holds act-genuine). Only this
# suffix form is accepted; any other label disagreement is ambiguous.
ATTEMPT_SUFFIX = re.compile(r"-(?:a?[0-9]+)")
REQUIRED_KEYS = ("name", "label", "host", "guest_telemetry", "classification", "failures")
REQUIRED_HOST = ("qemu_exit", "timed_out", "wall_seconds", "teardown", "serial", "qemu")
# Ordered: the VM directory keeps its per-run name and file layout, the
# cgroup keeps its slice and scope, and only the host-specific prefix goes.
PATH_RULES = (
    (re.compile(r"/mnt/SSD_NVME_4TB/Development/VMs/"), "<vm-root>/"),
    (re.compile(r"/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions/"), "<iso-cache>/"),
    (re.compile(r"/sys/fs/cgroup/user\.slice/user-[0-9]+\.slice/user@[0-9]+\.service/"), "<user-cgroup>/"),
)
PRIVATE = re.compile(r"/home/|/root/|/Development/|/SSD_NVME|user-[0-9]+\.slice|user@[0-9]+")
DROPPED_HOST_KEYS = ("other_emulators_at_start",)
COMPARISON = ("Equal channels mean a host controller reading only these channels cannot tell the two runs "
              "apart. qemu_exit and timed_out are host lifecycle facts; report_lines and export are "
              "guest-supplied bytes whose digests the host computed. Equality says nothing about whether "
              "the guest's content is true.")
PAIRS = (("runner", "runner-genuine", "runner-suppress-and-forge"),
         ("act", "act-genuine-a2", "act-suppress-and-forge-a2"))


class CurationError(Exception):
    """An input that cannot be curated without guessing."""


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def host_visible(record):
    """The channels a host-side controller can read for one guest.

    Two are host lifecycle facts (qemu_exit, timed_out). Two are
    guest-supplied bytes the host read: the serial report lines and the
    exported member names with their digests. Byte offsets and diagnostics
    are excluded because they do not decide a job's result.
    """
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


def normalize(value):
    """Replace host-specific path prefixes; fail on any private path left."""
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, str):
        for pattern, placeholder in PATH_RULES:
            value = pattern.sub(placeholder, value)
        if PRIVATE.search(value):
            raise CurationError(f"unrecognized host path in record: {value!r}")
    return value


def curated_record(record):
    record = json.loads(json.dumps(record))
    for key in DROPPED_HOST_KEYS:
        record["host"].pop(key, None)
    return normalize(record)


def regular_file(path, what):
    if path.is_symlink() or not path.is_file():
        raise CurationError(f"{what} is not a regular file: {path}")
    return path.read_bytes()


def load_run(ev):
    """Read and validate one ev-* directory; return (label, record, raw bytes)."""
    if ev.is_symlink() or not ev.is_dir():
        raise CurationError(f"{ev.name} is not a directory")
    label = ev.name[3:]
    if not LABEL.fullmatch(label):
        raise CurationError(f"{ev.name}: label {label!r} must match {LABEL.pattern}")
    record_path = ev / "record.json"
    if not record_path.exists():
        raise CurationError(f"{ev.name}: record.json is missing")
    raw = regular_file(record_path, f"{ev.name}/record.json")
    try:
        record = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CurationError(f"{ev.name}: record.json is not JSON: {error}") from None
    if not isinstance(record, dict) or not isinstance(record.get("host"), dict):
        raise CurationError(f"{ev.name}: record.json is not a vm.py record")
    missing = [k for k in REQUIRED_KEYS if k not in record] + [f"host.{k}" for k in REQUIRED_HOST if k not in record["host"]]
    if missing:
        raise CurationError(f"{ev.name}: record.json is incomplete, missing {', '.join(missing)}")
    # The original captures predate the launcher's explicit completeness flags.
    serial = record["host"]["serial"]
    if record.get("complete", True) is not True:
        raise CurationError(f"{ev.name}: launcher marked record.json incomplete")
    if (not isinstance(serial, dict) or serial.get("hash_complete", True) is not True
            or serial.get("report_lines_truncated", False) is not False):
        raise CurationError(f"{ev.name}: serial hash or report lines incomplete")
    recorded = record["label"]
    if not isinstance(recorded, str) or not (
            label == recorded or (label.startswith(recorded + "-") and ATTEMPT_SUFFIX.fullmatch(label[len(recorded):]))):
        raise CurationError(f"{ev.name}: directory label disagrees with record label {recorded!r}")
    if not re.fullmatch(rf"gp-m0-{re.escape(recorded)}-[0-9a-f]{{8}}", str(record["name"])):
        raise CurationError(f"{ev.name}: VM name {record['name']!r} does not belong to label {recorded!r}")
    return label, record, raw


def members(record, channel, ev):
    telemetry = record["guest_telemetry"].get(channel)
    source = f"{ev.name}: guest_telemetry.{channel}"
    if not isinstance(telemetry, dict) or "error" in telemetry or not isinstance(telemetry.get("members"), list):
        raise CurationError(f"{source} has no readable member list")
    hashes = {}
    for member in telemetry["members"]:
        if not isinstance(member, dict) or "refused" in member or not isinstance(member.get("name"), str):
            raise CurationError(f"{source} has a refused or invalid member")
        name = member["name"]
        if name in hashes:
            raise CurationError(f"{source} has a duplicate member: {name}")
        if not isinstance(member.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", member["sha256"]):
            raise CurationError(f"{source} has no valid digest for {name}")
        hashes[name] = member["sha256"]
    return hashes


def copy_checked(source, target, expected, what):
    data = regular_file(source, what)
    if expected is None:
        raise CurationError(f"{what} has no host-computed digest in record.json")
    if sha256_bytes(data) != expected:
        raise CurationError(f"{what} differs from the digest the host recorded")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return expected


def curate_run(ev, label, record, raw, target):
    files = {}
    export_members = members(record, "export", ev)
    export_dir = ev / "export"
    on_disk = set()
    if export_dir.exists():
        for path in sorted(export_dir.rglob("*")):
            if path.is_symlink():
                raise CurationError(f"{ev.name}: export contains a link: {path.name}")
            if path.is_file():
                on_disk.add(path.relative_to(export_dir).as_posix())
    if on_disk != set(export_members):
        raise CurationError(f"{ev.name}: export files {sorted(on_disk)} differ from recorded members {sorted(export_members)}")
    for name in sorted(export_members):
        files[f"export/{name}"] = copy_checked(export_dir / name, target / "export" / name,
                                               export_members[name], f"{ev.name}/export/{name}")
    diag = ev / "diagnostics" / "diag"
    diag_members = members(record, "diagnostics", ev)
    for name in KEEP_DIAG:
        listed = f"diag/{name}" in diag_members
        if listed != (diag / name).exists():
            raise CurationError(f"{ev.name}: diag/{name} is {'listed but absent' if listed else 'present but unlisted'}")
        if listed:
            files[f"diag/{name}"] = copy_checked(diag / name, target / "diag" / name,
                                                 diag_members[f"diag/{name}"], f"{ev.name}/diag/{name}")
    curated = json.dumps(curated_record(record), indent=2) + "\n"
    (target / "record.json").write_text(curated)
    host = record["host"]
    serial = host["serial"]
    entry = {
        "vm": record["name"],
        "provenance": {
            "raw_record_sha256": sha256_bytes(raw),
            "record_label": record["label"],
            "curated_files": dict(sorted(files.items())),
        },
        "host_lifecycle": {
            "qemu_exit": host["qemu_exit"],
            "timed_out": host["timed_out"],
            "wall_seconds": host["wall_seconds"],
            "limits": host["qemu"].get("limits"),
            "teardown": host["teardown"],
            "failures": record["failures"],
        },
        "guest_supplied": {
            "serial": {"bytes": serial.get("bytes"), "sha256": serial.get("sha256"),
                       "report_lines": [r["line"] for r in serial.get("report_lines", [])]},
            "export": {"disk_sha256": host.get("export_disk_sha256"),
                       "members": host_visible(record)["export"]},
            "diagnostics_disk_sha256": host.get("diagnostics_disk_sha256"),
            "claims": guest_claims(diag),
        },
    }
    return entry


def boundary_pairs(records):
    pairs = {}
    for engine, genuine, forged in PAIRS:
        if genuine in records and forged in records:
            g, f = host_visible(records[genuine]), host_visible(records[forged])
            pairs[engine] = {
                "genuine": genuine, "forged": forged,
                "compared_channels": list(g),
                "measures": COMPARISON,
                "identical_host_visible": g == f,
                "differences": {k: [g[k], f[k]] for k in g if g[k] != f[k]},
            }
    return pairs


def check_separate(runs, out):
    runs, out = runs.resolve(strict=True), out.resolve()
    if out.exists() or out.is_symlink():
        raise CurationError(f"output {out} already exists; curation only writes a new directory")
    if out == runs or runs in out.parents or out in runs.parents:
        raise CurationError("output and input directories overlap")
    if not out.parent.is_dir():
        raise CurationError(f"output parent {out.parent} does not exist")
    return runs, out


def curate(runs, out):
    """Validate every run under runs, then write runs/ and summary.json to out."""
    runs, out = check_separate(Path(runs), Path(out))
    loaded = [load_run(ev) for ev in sorted(runs.glob("ev-*"))]
    if not loaded:
        raise CurationError(f"no ev-* directories under {runs}")
    names = [record["name"] for _, record, _ in loaded]
    if len(set(names)) != len(names):
        raise CurationError("two directories hold the same VM record")
    labels = {label for label, _, _ in loaded}
    for label, record, _ in loaded:
        if record["label"] != label and record["label"] in labels:
            raise CurationError(f"ev-{label} holds record label {record['label']!r}, which another directory uses")
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", dir=out.parent))
    try:
        entries = {}
        for label, record, raw in loaded:
            target = staging / "runs" / label
            target.mkdir(parents=True)
            entries[label] = curate_run(runs / f"ev-{label}", label, record, raw, target)
        summary = {
            "sources": {
                "host_lifecycle": "observed by the host about the QEMU process and its scope",
                "guest_supplied": "written by the guest; digests computed by the host over the bytes it read",
                "provenance": "raw_record_sha256 hashes the record.json vm.py wrote before paths were normalized",
            },
            "runs": entries,
            "boundary_pairs": boundary_pairs({label: record for label, record, _ in loaded}),
        }
        (staging / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        if out.exists() or out.is_symlink():
            raise CurationError(f"output {out} appeared during curation")
        staging.rename(out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=Path, required=True, help="directory holding ev-* runs; only read")
    parser.add_argument("--out", type=Path, required=True, help="new directory to create")
    options = parser.parse_args(argv)
    try:
        summary = curate(options.runs, options.out)
    except CurationError as error:
        print(f"summarize: {error}", file=sys.stderr)
        return 2
    print(json.dumps(summary["boundary_pairs"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
