import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from django.db import IntegrityError, transaction
from django.test import override_settings

from hosting.models import RepositoryMode

from .base import BackendCase


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.legacy = self.root / "platform.sqlite3"
        self.database = self.root / "format-2/platform.sqlite3"

    def migrate(self, *, failure=None):
        result = subprocess.run(
            [sys.executable, "manage.py", "migrate", "--noinput", "--verbosity=0"],
            env=dict(os.environ, GIT_PLATFORM_DATA=str(self.root)),
            timeout=20,
            capture_output=True,
            text=True,
        )
        if failure:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(failure, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_fresh_install_and_repeat_keep_the_same_database(self):
        self.migrate()
        self.assertTrue(self.legacy.is_dir())
        self.assertTrue((self.database.parent / "ready").is_file())
        self.assertGreater(self.database.stat().st_size, 0)
        inode = self.database.stat().st_ino
        self.migrate()
        self.assertEqual(self.database.stat().st_ino, inode)
        (self.database.parent / "ready").unlink()
        self.migrate(failure="Incomplete Hybrid installation")
        self.assertEqual(self.database.stat().st_ino, inode)

    def test_retained_work_without_database_is_not_a_fresh_install(self):
        for name in ("repos/1.git", "spaces/private.git", "platform.sqlite3-wal"):
            with self.subTest(name=name):
                existing = self.root / name
                existing.parent.mkdir(exist_ok=True)
                existing.write_bytes(b"retained")
                self.migrate(failure="Missing database")
                self.assertEqual(existing.read_bytes(), b"retained")
                self.assertFalse(self.legacy.exists())
                self.assertFalse(self.database.parent.exists())
                existing.unlink()


class StorageTests(BackendCase):
    @override_settings(HYBRID_ENABLED=True)
    def test_old_visibility_client_and_sql_cannot_exit_hybrid(self):
        mode = RepositoryMode.objects.get()
        repo = mode.repo
        self.assertEqual(mode.mode, "private")
        repo.visibility = "public"
        repo.save(update_fields=["visibility"])
        mode.refresh_from_db()
        self.assertEqual((mode.version, mode.mode), (2, "public"))
        mode.mode, mode.store, mode.version = "hybrid", "a" * 32, 3
        mode.save()
        self.error(self.post(self.owner, self.url + "/visibility"), 409, "mode_transition_required")
        with self.assertRaises(IntegrityError), transaction.atomic():
            repo.visibility = "private"
            repo.save(update_fields=["visibility"])
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepositoryMode.objects.update(version=1)
