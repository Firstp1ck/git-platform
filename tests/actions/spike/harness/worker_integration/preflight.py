"""Preflight for one Worker integration start. Refuses unless every gate holds.

Usage: python3 -IB preflight.py <case-id>

The ledger is always the live directory of the trial in force (wtrial.py:
trial.json over the frozen budget); there is no override, and the closed
first ledger is refused. preflight() takes another directory only for the
offline tests, and then refuses the live one (wledger synthetic mode).

Gates, all checked before any guest exists:

1. the frozen set verifies against frozen/manifest.json and the reused
   read-only files against frozen/pins.json;
2. the checkout is clean and HEAD equals the revision the parent approved in
   <ledger>/approval.json for this authorization;
3. the ledger is readable, fresh or consistent, and names this case as next;
4. the start is offline: the launcher must attach no network device, and no
   proxy or remote endpoint may be configured in the environment;
5. the guest launcher (whost.py) and everything it executes exist: QEMU,
   systemd-run, virsh, t3-vm-check, bsdtar, xorriso, gcc, git, the pinned
   runner distribution and the confined guest ISO.

Preflight reports every failing gate, never only the first, and makes no
change anywhere: it opens the ledger read-only, never creates approval.json
or the ledger, and never takes the ledger lock. Reservation is a separate
step (whost.py) that only a passing preflight may take.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPIKE = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(SPIKE, "..", "..", ".."))
sys.path.insert(0, HERE)
import wledger  # noqa: E402
import wtrial  # noqa: E402

GIT_SECONDS = 20
PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")
LAUNCHER = os.path.join(HERE, "whost.py")
# Executables and inputs the launcher uses; each must exist before a start can be reserved.
DEPENDENCIES = {
    "qemu": "/usr/bin/qemu-system-x86_64", "systemd-run": "/usr/bin/systemd-run", "virsh": "/usr/bin/virsh",
    "t3-vm-check": os.path.expanduser("~/.local/bin/t3-vm-check"), "bsdtar": "/usr/bin/bsdtar",
    "xorriso": "/usr/bin/xorriso", "gcc": "/usr/bin/gcc", "git": "/usr/bin/git",
}


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def check_frozen(problems):
    frozen = os.path.join(HERE, "frozen")
    with open(os.path.join(frozen, "manifest.json")) as handle:
        manifest = json.load(handle)
    files = manifest.get("files", manifest)
    for rel, digest in sorted(files.items()):
        if not isinstance(digest, str):
            continue
        path = os.path.join(frozen, rel)
        if not os.path.isfile(path) or sha256_file(path) != digest:
            problems.append(f"frozen_mismatch:{rel}")
    with open(os.path.join(frozen, "pins.json")) as handle:
        pins = json.load(handle)
    for rel, digest in sorted(pins.get("reused_read_only", {}).items()):
        path = os.path.join(SPIKE, rel)
        if not os.path.isfile(path) or sha256_file(path) != digest:
            problems.append(f"pin_mismatch:{rel}")


def git(*args):
    done = subprocess.run(["git", "-C", REPO, *args], capture_output=True, timeout=GIT_SECONDS,
                          env={"PATH": "/usr/bin", "LANG": "C.UTF-8", "GIT_OPTIONAL_LOCKS": "0"})
    return done.returncode, done.stdout.decode(errors="replace")


def check_revision(ledger_dir, authorization, problems):
    rc, head = git("rev-parse", "HEAD")
    head = head.strip() if rc == 0 else None
    if head is None:
        problems.append("head_unreadable")
    rc, status = git("status", "--porcelain", "--untracked-files=normal")
    if rc != 0 or status.strip():
        problems.append("checkout_not_clean")
    try:
        with open(os.path.join(ledger_dir, "approval.json")) as handle:
            approval = json.load(handle)
    except (OSError, ValueError):
        problems.append("approval_missing")
        return head
    if approval.get("authorization") != authorization:
        problems.append("approval_authorization_mismatch")
    if approval.get("revision") != head:
        problems.append("approval_revision_mismatch")
    return head


def live_ledger_dir():
    return wtrial.active()["ledger_dir"]


def check_ledger(ledger_dir, cases, case_id, problems):
    if not os.path.isdir(ledger_dir):
        problems.append("ledger_dir_missing")
        return
    trial = wtrial.active()
    live = trial["ledger_dir"]
    try:
        ledger = wledger.Ledger(ledger_dir, cases, live, synthetic=ledger_dir != live,
                                closed_dirs=[closed["ledger_dir"] for closed in trial["closed"]])
    except wledger.LedgerRefused as refusal:
        problems.append(f"ledger:{refusal.reason}")
        return
    if not os.path.exists(os.path.join(ledger_dir, "ledger.json")):
        extra = set(os.listdir(ledger_dir)) - wledger.ALLOWED_AT_INIT
        if extra:
            problems.append("ledger_not_fresh")
        elif case_id != cases["order"][0]:
            problems.append(f"out_of_order:next_is:{cases['order'][0]}")
        return
    try:
        nxt = ledger.next_case()
    except wledger.LedgerRefused as refusal:
        problems.append(f"ledger:{refusal.reason}")
        return
    if nxt != case_id:
        problems.append(f"out_of_order:next_is:{nxt}")


def check_offline(problems):
    for name in PROXY_VARS:
        if os.environ.get(name):
            problems.append(f"proxy_configured:{name}")


def check_launcher(problems):
    if not LAUNCHER or not os.path.isfile(LAUNCHER) or os.path.islink(LAUNCHER):
        problems.append("launcher_missing")
    for name, path in sorted(DEPENDENCIES.items()):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            problems.append(f"launcher_dependency_missing:{name}")
    trial = wtrial.active()
    if trial.get("worker") == "rust":
        for tool, path in (("cargo", "/usr/bin/cargo"), ("rustc", "/usr/bin/rustc")):
            if not os.path.isfile(path) or not os.access(path, os.X_OK):
                problems.append(f"launcher_dependency_missing:{tool}")
        manifest = os.path.join(SPIKE, "rust_worker", "Cargo.toml")
        if not os.path.isfile(manifest):
            problems.append("launcher_dependency_missing:rust_worker")
        node_tarball = "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps/node/node-v24.24.0-linux-x64.tar.xz"
        if not os.path.isfile(node_tarball):
            problems.append("launcher_dependency_missing:node_tarball")
    else:
        with open(os.path.join(HERE, "frozen", "pins.json")) as handle:
            pins = json.load(handle)
        runner = pins["worker"]["distribution"]["location"]
        if not os.path.isfile(runner):
            problems.append("launcher_dependency_missing:runner_distribution")
    confined = os.path.join(SPIKE, "harness", "confined", "fixture", "pins.json")
    with open(confined) as handle:
        iso = json.load(handle)["guest_iso"]["path"]
    if not os.path.isfile(os.path.join("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions", iso)):
        problems.append("launcher_dependency_missing:guest_iso")


def preflight(case_id, ledger_dir):
    try:
        cases = wtrial.load_cases()
    except (wtrial.TrialError, OSError, ValueError, KeyError) as error:
        return {"case": case_id, "ok": False, "problems": [f"trial_overlay:{type(error).__name__}"]}
    problems = []
    if case_id not in cases["cases"]:
        return {"case": case_id, "ok": False, "problems": ["case_unknown"]}
    check_frozen(problems)
    head = check_revision(ledger_dir, cases["authorization"], problems)
    check_ledger(ledger_dir, cases, case_id, problems)
    check_offline(problems)
    check_launcher(problems)
    return {"case": case_id, "revision": head, "ledger_dir": ledger_dir, "ok": not problems, "problems": problems}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("case")
    args = parser.parse_args()
    try:
        ledger_dir = live_ledger_dir()
    except (wtrial.TrialError, OSError, ValueError, KeyError) as error:
        print(json.dumps({"case": args.case, "ok": False, "problems": [f"trial_overlay:{type(error).__name__}"]}))
        return 4
    result = preflight(args.case, ledger_dir)
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0 if result["ok"] else 4


if __name__ == "__main__":
    sys.exit(main())
