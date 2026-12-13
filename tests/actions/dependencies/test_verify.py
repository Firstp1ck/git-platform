"""Show that verify.py rejects changed locks, tarballs and records.

Builds one synthetic pinned action and one synthetic tarball in a temporary
directory, so it needs Git but no network and no real pin cache.
"""

import base64
import copy
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import verify

KEY = "demo@1.0.0"
URL = "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz"
LICENSE = b"MIT License\n\nCopyright (c) 2026 Demo\n"


def make_tarball(index=b"module.exports = 1;\n", license_text=LICENSE):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        files = {
            "package/package.json": json.dumps(
                {"name": "demo", "version": "1.0.0", "license": "MIT"}
            ).encode(),
            "package/index.js": index,
            "package/LICENSE": license_text,
        }
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def sri(data):
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deps-verify-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tarball = make_tarball()
        self.lock = {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "action"},
                "node_modules/demo": {"version": "1.0.0", "resolved": URL, "integrity": sri(self.tarball)},
                "node_modules/devonly": {"version": "2.0.0", "dev": True},
            },
        }
        self.tarballs = self.tmp / "tgz"
        self.tarballs.mkdir()
        (self.tarballs / verify.tarball_name(KEY)).write_bytes(self.tarball)
        self.manifest = {"action_pins": {"demo-action": self.commit_lock(self.lock)}}
        packages = {
            KEY: {
                "actions": ["demo-action"],
                "sha256": hashlib.sha256(self.tarball).hexdigest(),
                "license": "MIT",
                "notices": {"LICENSE": hashlib.sha256(LICENSE).hexdigest()},
            }
        }
        self.inventory = {"packages": packages, "aggregate_sha256": verify.aggregate_sha256(packages)}

    def commit_lock(self, lock):
        work = self.tmp / "work"
        lock_bytes = json.dumps(lock).encode()
        if not work.exists():
            subprocess.run(["git", "init", "-q", str(work)], check=True)
        (work / "package-lock.json").write_bytes(lock_bytes)
        env = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(work), "add", "package-lock.json"], check=True)
        subprocess.run(["git", "-C", str(work), *env, "commit", "-q", "-m", "lock"], check=True)
        commit = verify.git(work, "rev-parse", "HEAD").decode().strip()
        tree = verify.git(work, "rev-parse", "HEAD^{tree}").decode().strip()
        pins = self.tmp / "pins"
        pins.mkdir(exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(pins / f"{commit}.git")], check=True)
        return {"commit": commit, "tree": tree, "package_lock_sha256": hashlib.sha256(lock_bytes).hexdigest()}

    def run_verify(self, manifest=None, inventory=None, tarballs=True):
        return verify.verify(
            manifest or self.manifest,
            inventory or self.inventory,
            self.tmp / "pins",
            self.tarballs if tarballs else None,
        )

    def changed_inventory(self, **fields):
        inventory = copy.deepcopy(self.inventory)
        inventory["packages"][KEY].update(fields)
        inventory["aggregate_sha256"] = verify.aggregate_sha256(inventory["packages"])
        return inventory

    def assertRejected(self, errors, fragment):
        self.assertTrue(any(fragment in e for e in errors), errors)

    def test_unchanged_inputs_pass(self):
        self.assertEqual(self.run_verify(), [])
        self.assertEqual(self.run_verify(tarballs=False), [])

    def test_changed_tarball_byte_is_rejected(self):
        (self.tarballs / verify.tarball_name(KEY)).write_bytes(make_tarball(index=b"module.exports = 2;\n"))
        errors = self.run_verify()
        self.assertRejected(errors, "fails lock integrity")
        self.assertRejected(errors, "sha256 differs")

    def test_changed_notice_text_is_rejected(self):
        changed = make_tarball(license_text=LICENSE + b"extra\n")
        (self.tarballs / verify.tarball_name(KEY)).write_bytes(changed)
        self.assertRejected(self.run_verify(), "notice files")

    def test_changed_record_fields_are_rejected(self):
        self.assertRejected(self.run_verify(inventory=self.changed_inventory(sha256="0" * 64)), "sha256 differs")
        self.assertRejected(self.run_verify(inventory=self.changed_inventory(license="ISC")), "license")
        self.assertRejected(self.run_verify(inventory=self.changed_inventory(notices={})), "flags")
        self.assertRejected(self.run_verify(inventory=self.changed_inventory(actions=["other"])), "actions")

    def test_stale_aggregate_is_rejected(self):
        inventory = copy.deepcopy(self.inventory)
        inventory["aggregate_sha256"] = "0" * 64
        self.assertRejected(self.run_verify(inventory=inventory, tarballs=False), "aggregate_sha256")

    def test_extra_or_missing_package_is_rejected(self):
        inventory = copy.deepcopy(self.inventory)
        inventory["packages"]["ghost@0.0.1"] = inventory["packages"][KEY]
        self.assertRejected(self.run_verify(inventory=inventory, tarballs=False), "not in any lock")

    def test_lock_not_matching_manifest_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["action_pins"]["demo-action"]["package_lock_sha256"] = "0" * 64
        self.assertRejected(self.run_verify(manifest=manifest), "package-lock.json sha256")

    def test_unexpected_fetch_target_is_rejected(self):
        lock = copy.deepcopy(self.lock)
        lock["packages"]["node_modules/demo"]["resolved"] = "https://example.invalid/demo-1.0.0.tgz"
        manifest = {"action_pins": {"demo-action": self.commit_lock(lock)}}
        self.assertRejected(self.run_verify(manifest=manifest), "resolved")

    def run_cli(self, *args):
        manifest_path = self.tmp / "manifest.json"
        manifest_path.write_text(json.dumps(self.manifest))
        return subprocess.run(
            [sys.executable, "-IB", verify.__file__, "--pins", str(self.tmp / "pins"),
             "--manifest", str(manifest_path), "--inventory", str(self.tmp / "absent.json"), *args],
            capture_output=True, text=True, timeout=10,
        )

    def test_urls_require_all_pins_but_no_inventory(self):
        result = self.run_cli("--urls")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{verify.tarball_name(KEY)} {URL}\n")
        self.manifest["action_pins"]["demo-action"]["tree"] = "0" * 40
        result = self.run_cli("--urls")
        self.assertEqual(result.returncode, 1)
        self.assertIn("tree", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_urls_cannot_silently_skip_archive_verification(self):
        result = self.run_cli("--urls", "--tarballs", str(self.tarballs))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--tarballs", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_invalid_tarball_directory_is_one_error(self):
        for path in ("", self.tmp / "missing", self.tarballs / verify.tarball_name(KEY)):
            with self.subTest(path=path):
                errors = verify.verify(self.manifest, self.inventory, self.tmp / "pins", path)
                self.assertEqual(len(errors), 1)
                self.assertIn("directory", errors[0])
                self.assertIn(repr(str(path)), errors[0])


if __name__ == "__main__":
    unittest.main()
