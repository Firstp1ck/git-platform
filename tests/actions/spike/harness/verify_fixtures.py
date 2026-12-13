"""Check the frozen M0 fixtures against the compatibility manifest.

    python3 -I tests/actions/spike/harness/verify_fixtures.py [--pins <dir>]

Checks every frozen file's SHA-256 and size, rebuilds each companion
repository commit with the recorded identity, and, with --pins, checks the
cached action commits, trees, entry files and licenses. Exits 1 on any
mismatch.
"""
import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ACTIONS = pathlib.Path(__file__).resolve().parents[2]
IDENTITY = {
    "GIT_AUTHOR_NAME": "Fixture Author", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture Author", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-12-13T00:00:00+00:00", "GIT_COMMITTER_DATE": "2026-12-13T00:00:00+00:00",
}


def load_manifest():
    return json.loads((ACTIONS / "compatibility/manifest.json").read_text())


def check_bytes(path, data, manifest):
    want = manifest["files"][path]
    ok = hashlib.sha256(data).hexdigest() == want["sha256"] and len(data) == want["size"]
    return [] if ok else [path]


def check_files(manifest=None):
    manifest = manifest or load_manifest()
    bad = []
    for path in manifest["files"]:
        bad += check_bytes(path, (ACTIONS / path).read_bytes(), manifest)
    listed = set(manifest["files"])
    for root, dirs, files in os.walk(ACTIONS / "spike"):
        rel = pathlib.Path(root).relative_to(ACTIONS)
        if rel.parts[1:2] and rel.parts[1] in ("harness", "evidence"):
            dirs[:] = []
            continue
        for name in files:
            if str(rel / name) not in listed:
                bad.append(f"unlisted {rel / name}")
    return bad


def _git(args, cwd, env=None):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def check_companions(manifest=None):
    manifest = manifest or load_manifest()
    bad = []
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **IDENTITY,
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for name, repo in manifest["companion_repositories"]["repositories"].items():
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp) / "r"
            shutil.copytree(ACTIONS / repo["source_dir"], work)
            _git(["init", "-q", "-b", "main", "."], work, env)
            _git(["add", "-A"], work, env)
            _git(["-c", "commit.gpgsign=false", "commit", "-q", "-m", f"fixture: {name}"], work, env)
            if _git(["rev-parse", "HEAD"], work, env) != repo["commit"] or \
               _git(["rev-parse", "HEAD^{tree}"], work, env) != repo["tree"]:
                bad.append(name)
    return bad


def build_companion(name, dest, manifest=None):
    """Rebuild one companion repository as a bare repo and verify its commit."""
    manifest = manifest or load_manifest()
    repo = manifest["companion_repositories"]["repositories"][name]
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **IDENTITY,
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp) / "r"
        shutil.copytree(ACTIONS / repo["source_dir"], work)
        _git(["init", "-q", "-b", "main", "."], work, env)
        _git(["add", "-A"], work, env)
        _git(["-c", "commit.gpgsign=false", "commit", "-q", "-m", f"fixture: {name}"], work, env)
        if _git(["rev-parse", "HEAD"], work, env) != repo["commit"]:
            raise RuntimeError(f"companion {name} commit mismatch")
        _git(["clone", "-q", "--bare", str(work), str(dest)], tmp, env)
    return repo["commit"]


def check_pins(pins_dir, manifest=None):
    manifest = manifest or load_manifest()
    bad = []
    for pin_id, pin in manifest["action_pins"].items():
        git_dir = pathlib.Path(pins_dir) / f"{pin['commit']}.git"
        ref = "refs/heads/frozen"
        try:
            if _git(["--git-dir", str(git_dir), "rev-parse", ref], ".") != pin["commit"] or \
               _git(["--git-dir", str(git_dir), "rev-parse", ref + "^{tree}"], ".") != pin["tree"]:
                bad.append(f"{pin_id}: commit or tree")
            files = dict(pin["entry_files_sha256"], LICENSE=pin["license"]["sha256"])
            for rel, digest in files.items():
                blob = subprocess.run(["git", "--git-dir", str(git_dir), "show", f"{ref}:{rel}"],
                                      check=True, capture_output=True).stdout
                if hashlib.sha256(blob).hexdigest() != digest:
                    bad.append(f"{pin_id}: {rel}")
        except subprocess.CalledProcessError as error:
            bad.append(f"{pin_id}: {error}")
    return bad


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pins")
    parser.add_argument("--build", nargs=2, metavar=("NAME", "DEST"))
    args = parser.parse_args()
    manifest = load_manifest()
    if args.build:
        print(build_companion(args.build[0], args.build[1], manifest))
        return
    bad = check_files(manifest) + check_companions(manifest)
    if args.pins:
        bad += check_pins(args.pins, manifest)
    print(json.dumps({"manifest_version": manifest["manifest_version"], "files": len(manifest["files"]),
                      "companions": len(manifest["companion_repositories"]["repositories"]),
                      "pins_checked": bool(args.pins), "mismatches": bad}, indent=2))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
