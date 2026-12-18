"""Check the M0 action dependency inventory against pinned lockfiles and tarballs.

Usage, from the repository root (Python standard library and Git only):

    python3 -I tests/actions/dependencies/verify.py --pins DIR [--tarballs DIR]
    python3 -I tests/actions/dependencies/verify.py --pins DIR --urls

DIR for --pins holds one Git repository per pinned action, named <commit>.git,
containing that commit. --tarballs holds npm tarballs named by tarball_name().
--urls prints "<file> <url>" for each tarball so they can be fetched by hand.
Exit status 0 means every check passed; otherwise each failure is printed.
Nothing here downloads, installs, extracts or executes package code. Archive
bytes are hashed before they are decompressed, and each archive is read once
within ``Limits``.
"""

import argparse
import base64
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import zlib
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
MANIFEST = HERE.parent / "compatibility" / "manifest.json"
INVENTORY = HERE / "inventory.json"
REGISTRY = "https://registry.npmjs.org/"


class Limits(NamedTuple):
    """Per-archive bounds, enforced while reading.

    The largest pinned tarball is 9.6 MB compressed (typescript@3.9.10) and
    54.3 MB expanded, the most members in one is 1054 and the largest
    package.json is 7.9 KB. The defaults leave room for re-pinned versions
    without allowing an archive to grow without bound.
    """

    compressed: int = 64 * 1024 * 1024
    expanded: int = 128 * 1024 * 1024
    members: int = 4096
    metadata: int = 256 * 1024


LIMITS = Limits()
NOTICE_NAME = re.compile(r"^(licen[sc]e|copying|copyright|notice)[^/]*$", re.I)


def tarball_name(key):
    """Return the local file name for the tarball of ``name@version``."""
    return key.replace("/", "__") + ".tgz"


def aggregate_sha256(packages):
    """SHA-256 of the sorted UTF-8 lines ``name@version tarball_sha256\\n``."""
    lines = sorted(f"{key} {entry['sha256']}\n" for key, entry in packages.items())
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=60
    ).stdout


def lock_entries(pins_dir, pin, errors, action):
    """Yield (name@version, lock entry) for non-dev packages of one pinned lockfile.

    Optional entries are included. The lock bytes must match the manifest digest
    and the commit must have the manifest tree, so the pins stay in one place.
    """
    commit = pin["commit"]
    repo = Path(pins_dir) / f"{commit}.git"
    try:
        tree = git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}").decode().strip()
        lock = git(repo, "show", f"{commit}:package-lock.json")
    except (subprocess.SubprocessError, OSError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            detail = exc.stderr.decode(errors="replace").strip()
        errors.append(f"{action}: cannot read {commit} from {repo}: {detail}")
        return
    if tree != pin["tree"]:
        errors.append(f"{action}: tree {tree} != manifest {pin['tree']}")
    digest = hashlib.sha256(lock).hexdigest()
    if digest != pin["package_lock_sha256"]:
        errors.append(f"{action}: package-lock.json sha256 {digest} != manifest")
        return
    for path, entry in json.loads(lock)["packages"].items():
        if not path or entry.get("dev"):
            continue
        name = entry.get("name") or path.rsplit("node_modules/", 1)[1]
        yield f"{name}@{entry['version']}", entry


def collect(manifest, pins_dir, errors):
    """Derive {name@version: {"actions", "integrity", "sha1_only", "url"}} from the locks."""
    derived = {}
    for action, pin in manifest["action_pins"].items():
        for key, entry in lock_entries(pins_dir, pin, errors, action):
            name, version = key.rsplit("@", 1)
            url = f"{REGISTRY}{name}/-/{name.split('/')[-1]}-{version}.tgz"
            if entry.get("resolved") != url:
                errors.append(f"{action}: {key} resolved {entry.get('resolved')!r}, expected {url}")
            item = derived.setdefault(
                key, {"actions": set(), "integrity": set(), "sha1_only": set(), "url": url}
            )
            item["actions"].add(action)
            item["integrity"].add(entry["integrity"])
            if entry["integrity"].startswith("sha1-"):
                item["sha1_only"].add(action)
    return derived


class ArchiveLimit(Exception):
    """An archive needs more resources than ``Limits`` allows."""


class _ExpandedReader:
    """Pass decompressed bytes through, failing once more than ``limit`` were read.

    GzipFile.read(n) returns at most n bytes, so a highly compressed member
    cannot expand past the limit inside a single read.
    """

    def __init__(self, stream, limit):
        self.stream, self.limit, self.total = stream, limit, 0

    def read(self, size):
        data = self.stream.read(min(size, self.limit + 1 - self.total))
        self.total += len(data)
        if self.total > self.limit:
            raise ArchiveLimit(f"expands past {self.limit} bytes")
        return data


def read_tarball(path, limits):
    """Return the bytes of ``path`` or raise ArchiveLimit, reading at most one byte past the limit."""
    if path.stat().st_size > limits.compressed:
        raise ArchiveLimit(f"{path} larger than {limits.compressed} bytes")
    with path.open("rb") as file:
        data = file.read(limits.compressed + 1)
    if len(data) > limits.compressed:
        raise ArchiveLimit(f"{path} larger than {limits.compressed} bytes")
    return data


def scan_archive(key, data, limits, errors):
    """Read the regular files of a gzipped tar once, front to back.

    Return (roots, package.json objects or None, {notice path below root: [sha256]}).
    Path problems are appended to ``errors`` and scanning continues; a broken
    stream or an exceeded limit raises.
    """
    roots, metas, notices = set(), [], {}
    stream = _ExpandedReader(gzip.GzipFile(fileobj=io.BytesIO(data)), limits.expanded)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for count, member in enumerate(archive, 1):
            if count > limits.members:
                raise ArchiveLimit(f"more than {limits.members} archive members")
            if not member.isfile():
                continue
            parts = member.name.split("/")
            if len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
                errors.append(f"{key}: ambiguous regular file path {member.name!r}")
                continue
            roots.add(parts[0])
            below = "/".join(parts[1:])
            if below == "package.json":
                if member.size > limits.metadata:
                    errors.append(f"{key}: {member.name} has {member.size} bytes, limit {limits.metadata}")
                    metas.append(None)
                    continue
                try:
                    meta = json.loads(archive.extractfile(member).read())
                except (ValueError, RecursionError) as exc:
                    errors.append(f"{key}: {member.name} is not valid JSON: {exc}")
                    metas.append(None)
                    continue
                if not isinstance(meta, dict):
                    errors.append(f"{key}: {member.name} holds {type(meta).__name__}, not an object")
                    meta = None
                metas.append(meta)
            elif NOTICE_NAME.match(parts[-1]):
                digest = hashlib.sha256()
                source = archive.extractfile(member)
                while chunk := source.read(1 << 16):
                    digest.update(chunk)
                notices.setdefault(below, []).append(digest.hexdigest())
    return roots, metas, notices


def check_tarball(key, data, entry, integrity, errors, limits):
    """Check hashes first; only bytes that match every pinned digest are decompressed."""
    hash_errors = []
    for sri in sorted(integrity):
        algorithm, expected = sri.split("-", 1)
        if hashlib.new(algorithm, data).digest() != base64.b64decode(expected):
            hash_errors.append(f"{key}: tarball fails lock integrity {sri}")
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        hash_errors.append(f"{key}: tarball sha256 differs from inventory")
    if hash_errors:
        errors.extend(hash_errors)
        errors.append(f"{key}: package.json and notice files not verified, archive failed hash checks")
        return
    roots, metas, notices = scan_archive(key, data, limits, errors)
    if len(roots) > 1:
        errors.append(f"{key}: regular files under several top-level directories {sorted(roots)}")
    if len(metas) != 1:
        errors.append(f"{key}: expected one top-level package.json, found {len(metas)}")
    duplicates = sorted(path for path, digests in notices.items() if len(digests) > 1)
    if duplicates:
        errors.append(f"{key}: duplicate notice paths {duplicates}")
    if len(roots) > 1 or duplicates:
        errors.append(f"{key}: notice files not verified, archive layout is ambiguous")
    else:
        flat = {path: digests[0] for path, digests in sorted(notices.items())}
        if flat != entry["notices"]:
            errors.append(f"{key}: notice files {flat} != inventory {entry['notices']}")
    meta = metas[0] if len(metas) == 1 and len(roots) == 1 else None
    if meta is None:
        return
    if f"{meta.get('name')}@{meta.get('version')}" != key:
        errors.append(f"{key}: package.json says {meta.get('name')}@{meta.get('version')}")
    if meta.get("license") != entry["license"]:
        errors.append(f"{key}: package.json license {meta.get('license')!r} != {entry['license']!r}")


def verify(manifest, inventory, pins_dir, tarballs_dir=None, limits=LIMITS):
    """Return a list of failures; empty means the inventory matches its evidence."""
    if tarballs_dir is not None and (not tarballs_dir or not Path(tarballs_dir).is_dir()):
        return [f"invalid tarball directory: {str(tarballs_dir)!r}"]
    errors = []
    packages = inventory["packages"]
    derived = collect(manifest, pins_dir, errors)
    if errors:
        return errors
    for key in sorted(set(derived) ^ set(packages)):
        errors.append(f"{key}: {'missing from inventory' if key in derived else 'not in any lock'}")
    for key in sorted(set(derived) & set(packages)):
        item, entry = derived[key], packages[key]
        if sorted(item["actions"]) != entry["actions"]:
            errors.append(f"{key}: actions {sorted(item['actions'])} != inventory {entry['actions']}")
        if sorted(item["sha1_only"]) != entry.get("sha1_only_in", []):
            errors.append(f"{key}: SHA-1-only lock pins {sorted(item['sha1_only'])} != inventory")
        expected_flags = (["license-missing"] if entry["license"] is None else []) + (
            [] if entry["notices"] else ["notice-missing"]
        )
        if entry.get("flags", []) != expected_flags:
            errors.append(f"{key}: flags {entry.get('flags', [])} != {expected_flags}")
        if tarballs_dir is None:
            continue
        path = Path(tarballs_dir) / tarball_name(key)
        try:
            if not path.is_file():
                errors.append(f"{key}: missing tarball {path}")
                continue
            check_tarball(key, read_tarball(path, limits), entry, item["integrity"], errors, limits)
        except ArchiveLimit as exc:
            errors.append(f"{key}: archive refused: {exc}")
        except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError, KeyError) as exc:
            errors.append(f"{key}: unreadable tarball: {exc}")
    if aggregate_sha256(packages) != inventory["aggregate_sha256"]:
        errors.append("aggregate_sha256 does not match the package records")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pins", required=True, help="directory of <commit>.git repositories")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tarballs", help="directory of npm tarballs to check")
    mode.add_argument("--urls", action="store_true", help="print '<file> <url>' and exit")
    parser.add_argument("--manifest", default=MANIFEST, type=Path)
    parser.add_argument("--inventory", default=INVENTORY, type=Path)
    args = parser.parse_args(argv)
    manifest = json.loads(args.manifest.read_text())
    if args.urls:
        errors = []
        derived = collect(manifest, args.pins, errors)
        if not errors:
            for key in sorted(derived):
                print(tarball_name(key), derived[key]["url"])
    else:
        inventory = json.loads(args.inventory.read_text())
        errors = verify(manifest, inventory, args.pins, args.tarballs)
        if not errors:
            scope = "locks and tarballs" if args.tarballs is not None else "locks"
            print(f"ok: {len(inventory['packages'])} packages match {scope}")
    for error in errors:
        print("FAIL", error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
