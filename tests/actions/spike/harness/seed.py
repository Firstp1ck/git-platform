#!/usr/bin/env python3
"""Assemble one guest seed directory from verified local inputs.

Usage: python3 -I seed.py --scenario DIR --out DIR [--runner] [--act]
           [--actions] [--allow-root DIR ...] [--file SRC=DEST ...]
           [--deadline SECONDS]

The seed always holds the guest entry point, the signed Arch packages from
the parent's read-only cache and the verified Node 24.24.0 bundle. The
optional parts add the verified runner 2.339.0 (bin and node24 only), the
verified act 0.2.99 binary and gzip tarballs of the four pinned action trees
built from the parent's pin cache with `git archive`.

--out must not exist; its parent must be a real directory. The seed is
created exclusively and removed again only if this invocation fails while
building it. Each --file SRC must be a regular file or a tree of regular
files and directories beneath an --allow-root, with no symlink anywhere;
DEST is a relative path of plain names that must not already exist under
the seed's scenario directory.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

HARNESS = Path(__file__).resolve().parent
sys.path.insert(0, str(HARNESS))
from case_args import INTEGER_BOUNDS  # noqa: E402

SPIKE = HARNESS.parent
CACHE = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions")
DEPS = Path("/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps")
NODE = DEPS / "node/node-v24.24.0-linux-x64"
RUNNER = DEPS / "runner/x"
ACT_TAR = DEPS / "act/act_Linux_x86_64.tar.gz"
PINS_JSON = SPIKE / "evidence/pins.json"
PINS = {
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
    "actions/download-artifact": "634f93cb2916e3fdff6788551b99b062d0335ce0",
    "actions/checkout": "11d5960a326750d5838078e36cf38b85af677262",
    "actions/cache": "0057852bfaa89a56745cba8c7296529d2fc39830",
}
DEST_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
FILE_ENTRY_LIMIT = 50000
FILE_BYTE_LIMIT = 4 << 30


class Refused(Exception):
    pass


def pinned_act_sha256(pins_path=PINS_JSON):
    digest = json.loads(Path(pins_path).read_text())["act"]["sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise Refused(f"{pins_path} act.sha256 is not a full SHA-256 digest")
    return digest


def check_digest(path, expected):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise Refused(f"{path} SHA-256 {digest.hexdigest()} does not match the pinned {expected}")


def no_symlinks(path, what):
    absolute = os.path.abspath(path)
    if not os.path.lexists(absolute):
        raise Refused(f"{what} {path} does not exist")
    if os.path.realpath(absolute) != absolute:
        raise Refused(f"{what} {path} is or passes through a symlink")
    return Path(absolute)


def check_tree(root, what):
    """Refuse anything but regular files and directories, and bound the tree."""
    mode = os.lstat(root).st_mode
    if stat.S_ISREG(mode):
        return
    if not stat.S_ISDIR(mode):
        raise Refused(f"{what} {root} is not a regular file or directory")
    entries = size = 0
    for parent, dirs, files in os.walk(root, followlinks=False):
        for entry in dirs + files:
            info = os.lstat(os.path.join(parent, entry))
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise Refused(f"{what} contains {os.path.join(parent, entry)}, which is not a regular file or directory")
            entries += 1
            size += info.st_size if stat.S_ISREG(info.st_mode) else 0
            if entries > FILE_ENTRY_LIMIT or size > FILE_BYTE_LIMIT:
                raise Refused(f"{what} {root} exceeds {FILE_ENTRY_LIMIT} entries or {FILE_BYTE_LIMIT} bytes")


def add_file(item, scenario, allow_roots):
    """Copy one validated SRC=DEST input into the scenario directory."""
    src, sep, dest = item.rpartition("=")
    if not sep or not src:
        raise Refused(f"--file {item!r} must be SRC=DEST")
    parts = dest.split("/")
    if len(parts) > 8 or not all(DEST_PART.fullmatch(part) for part in parts):
        raise Refused(f"--file destination {dest!r} must be up to 8 plain names separated by '/'")
    source = no_symlinks(src, "--file source")
    if not any(os.path.commonpath([source, root]) == str(root) and source != root for root in allow_roots):
        raise Refused(f"--file source {source} is not beneath an --allow-root")
    if os.path.commonpath([source, scenario.parent]) == str(scenario.parent):
        raise Refused(f"--file source {source} is inside the seed being built")
    check_tree(source, "--file source")
    target = scenario.joinpath(*parts)
    if os.path.lexists(target):
        raise Refused(f"--file destination {dest!r} already exists in the seed")
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.path.realpath(target.parent) != str(target.parent):
        raise Refused(f"--file destination {dest!r} escapes the seed scenario directory")
    # Links are copied as links, never followed, so a source swapped after the check cannot pull in host files;
    # the recheck then refuses the copy.
    if source.is_dir():
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target, follow_symlinks=False)
    check_tree(target, "--file copy")


def build(o, out):
    (out / "pkg").mkdir()
    shutil.copy2(HARNESS / "guest/check", out / "check")
    shutil.copytree(HARNESS / "guest", out / "harness")
    for pkg in sorted((CACHE / "packages").glob("*.pkg.tar.zst")):
        shutil.copy2(pkg, out / "pkg" / pkg.name)
    shutil.copytree(NODE, out / "node", symlinks=True)
    shutil.copytree(o.scenario, out / "scenario")
    (out / "scenario/deadline").write_text(f"{o.deadline}\n")
    for item in o.file:
        add_file(item, out / "scenario", o.allow_root)
    if o.runner:
        (out / "runner/externals").mkdir(parents=True)
        shutil.copytree(RUNNER / "bin", out / "runner/bin", symlinks=True)
        shutil.copytree(RUNNER / "externals/node24", out / "runner/externals/node24", symlinks=True)
    if o.act:
        check_digest(ACT_TAR, pinned_act_sha256())
        (out / "act").mkdir()
        subprocess.run(["bsdtar", "-xf", str(ACT_TAR), "-C", str(out / "act"), "act"], check=True)
    if o.actions:
        for name, sha in PINS.items():
            target = out / "actions" / name
            target.mkdir(parents=True)
            repo = CACHE / "pins" / f"{sha}.git"
            prefix = f"{name.replace('/', '-')}-{sha[:7]}/"
            with open(target / f"{sha}.tar.gz", "wb") as handle:
                subprocess.run(["git", "--git-dir", str(repo), "archive", "--format=tar.gz",
                                f"--prefix={prefix}", sha], stdout=handle, check=True)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--runner", action="store_true")
    p.add_argument("--act", action="store_true")
    p.add_argument("--actions", action="store_true")
    p.add_argument("--allow-root", type=Path, action="append", default=[])
    p.add_argument("--file", action="append", default=[])
    p.add_argument("--deadline", type=int, default=240)
    o = p.parse_args(argv)
    try:
        low, high = INTEGER_BOUNDS["deadline"]
        if not low <= o.deadline <= high:
            raise Refused(f"--deadline must be from {low} to {high} seconds")
        if o.file and not o.allow_root:
            raise Refused("--file needs at least one --allow-root")
        o.allow_root = [Path(os.path.realpath(root)) for root in o.allow_root]
        o.scenario = no_symlinks(o.scenario, "--scenario")
        if o.scenario.parent != HARNESS / "scenarios" or not o.scenario.is_dir():
            raise Refused(f"--scenario must be a directory in {HARNESS / 'scenarios'}")
        out = Path(os.path.abspath(o.out))
        if os.path.lexists(out):
            raise Refused(f"--out {out} already exists; nothing was removed")
        if not no_symlinks(out.parent, "--out parent").is_dir():
            raise Refused(f"--out parent {out.parent} is not a directory")
        out.mkdir()
    except (Refused, OSError) as error:
        sys.exit(f"seed refused: {error}")
    try:
        build(o, out)
    except BaseException as error:
        # The directory was created exclusively above, so it holds only this invocation's partial seed.
        shutil.rmtree(out)
        if isinstance(error, Refused):
            sys.exit(f"seed refused: {error}")
        raise
    print(out)


if __name__ == "__main__":
    main()
