#!/usr/bin/env python3
"""Assemble one guest seed directory from verified local inputs.

Usage: python3 -I seed.py --scenario DIR --out DIR [--runner] [--act]
           [--actions] [--file SRC=DEST ...] [--deadline SECONDS]

The seed always holds the guest entry point, the signed Arch packages from
the parent's read-only cache and the verified Node 24.24.0 bundle. The
optional parts add the verified runner 2.339.0 (bin and node24 only), the
verified act 0.2.99 binary and gzip tarballs of the four pinned action trees
built from the parent's pin cache with `git archive`.
"""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

HARNESS = Path(__file__).resolve().parent
CACHE = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions")
DEPS = Path("/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps")
NODE = DEPS / "node/node-v24.24.0-linux-x64"
RUNNER = DEPS / "runner/x"
ACT_TAR = DEPS / "act/act_Linux_x86_64.tar.gz"
ACT_SHA256 = "244abf6b"  # prefix check; full digest is recorded in pins.json
PINS = {
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
    "actions/download-artifact": "634f93cb2916e3fdff6788551b99b062d0335ce0",
    "actions/checkout": "11d5960a326750d5838078e36cf38b85af677262",
    "actions/cache": "0057852bfaa89a56745cba8c7296529d2fc39830",
}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--runner", action="store_true")
    p.add_argument("--act", action="store_true")
    p.add_argument("--actions", action="store_true")
    p.add_argument("--file", action="append", default=[])
    p.add_argument("--deadline", type=int, default=240)
    o = p.parse_args()
    if o.out.exists():
        shutil.rmtree(o.out)
    (o.out / "pkg").mkdir(parents=True)
    shutil.copy2(HARNESS / "guest/check", o.out / "check")
    shutil.copytree(HARNESS / "guest", o.out / "harness")
    for pkg in sorted((CACHE / "packages").glob("*.pkg.tar.zst")):
        shutil.copy2(pkg, o.out / "pkg" / pkg.name)
    shutil.copytree(NODE, o.out / "node", symlinks=True)
    shutil.copytree(o.scenario, o.out / "scenario")
    (o.out / "scenario/deadline").write_text(f"{o.deadline}\n")
    for item in o.file:
        src, dest = item.split("=", 1)
        target = o.out / "scenario" / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        if Path(src).is_dir():
            shutil.copytree(src, target, symlinks=True)
        else:
            shutil.copy2(src, target)
    if o.runner:
        (o.out / "runner/externals").mkdir(parents=True)
        shutil.copytree(RUNNER / "bin", o.out / "runner/bin", symlinks=True)
        shutil.copytree(RUNNER / "externals/node24", o.out / "runner/externals/node24", symlinks=True)
    if o.act:
        digest = hashlib.sha256(ACT_TAR.read_bytes()).hexdigest()
        if not digest.startswith(ACT_SHA256):
            sys.exit("act archive digest mismatch")
        (o.out / "act").mkdir()
        subprocess.run(["bsdtar", "-xf", str(ACT_TAR), "-C", str(o.out / "act"), "act"], check=True)
    if o.actions:
        for name, sha in PINS.items():
            target = o.out / "actions" / name
            target.mkdir(parents=True)
            repo = CACHE / "pins" / f"{sha}.git"
            prefix = f"{name.replace('/', '-')}-{sha[:7]}/"
            with open(target / f"{sha}.tar.gz", "wb") as handle:
                subprocess.run(["git", "--git-dir", str(repo), "archive", "--format=tar.gz",
                                f"--prefix={prefix}", sha], stdout=handle, check=True)
    print(o.out)


if __name__ == "__main__":
    main()
