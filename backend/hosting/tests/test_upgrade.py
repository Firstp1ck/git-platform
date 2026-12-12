import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class UpgradeTests(unittest.TestCase):
    def test_populated_upgrade_preserves_legacy_rows_and_relationship_guards(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def migrate(*target, check=True):
            return subprocess.run(
                [sys.executable, "manage.py", "migrate", *target, "--noinput", "--verbosity=0"],
                env=dict(os.environ, GIT_PLATFORM_DATA=str(root)),
                check=check,
                capture_output=not check,
                timeout=20,
            )

        migrate("auth")
        migrate("hosting", "0004")

        def guards(db):
            return db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
            ).fetchall()

        database = root / "platform.sqlite3"
        tokens = [(i, hashlib.sha256(str(i).encode()).hexdigest()) for i in range(1, 1002)]
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            before = guards(db)
            self.assertEqual(len(before), 12)
            db.executemany(
                """INSERT INTO auth_user
              (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(?,?,'!',0,'','','',0,1,CURRENT_TIMESTAMP)""",
                ((i, f"account{i}") for i in range(1, 1003)),
            )
            db.execute(
                "INSERT INTO hosting_repository(id,owner_id,name,ready) VALUES(1,1,'legacy',1)"
            )
            db.execute("""INSERT INTO hosting_grant(repo_id,user_id,role)
              SELECT 1,id,'reader' FROM auth_user WHERE id>1""")
            db.executemany("INSERT INTO hosting_token(id,user_id,digest) VALUES(?,1,?)", tokens)
        migrate()
        with closing(sqlite3.connect(database)) as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(guards(db), before)
            self.assertEqual(
                db.execute("SELECT name,visibility FROM hosting_repository").fetchall(),
                [("legacy", "private")],
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM hosting_grant WHERE repo_id=1").fetchone(), (1001,)
            )
            self.assertEqual(
                db.execute("""SELECT id,digest FROM hosting_token
                WHERE scope='account' AND user_id=1 AND repo_id IS NULL AND issuance_id IS NULL ORDER BY id""").fetchall(),
                tokens,
            )
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                "INSERT INTO hosting_issuance(id, user_id, identifier) VALUES(1,1,?)", ("a" * 32,)
            )
            db.execute(
                """INSERT INTO hosting_token(user_id, digest, scope, repo_id, issuance_id)
                VALUES(1, ?, 'read', 1, 1)""",
                ("b" * 64,),
            )
        result = migrate("hosting", "0004", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Removing token scopes would grant account access", result.stderr)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(
                db.execute("SELECT scope FROM hosting_token WHERE issuance_id=1").fetchone(),
                ("read",),
            )
