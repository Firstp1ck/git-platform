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
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def migrate(*target, check=True):
            return subprocess.run(
                [sys.executable, "manage.py", "migrate", *target, "--noinput", "--verbosity=0"],
                env=dict(os.environ, GIT_PLATFORM_DATA=str(root)),
                check=check,
                capture_output=not check,
                timeout=20,
            )

        self.migrate = migrate
        self.database = root / "platform.sqlite3"
        migrate("auth")

    def test_populated_upgrade_preserves_legacy_rows_and_relationship_guards(self):
        migrate = self.migrate
        migrate("hosting", "0004")

        def guards(db):
            return db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
            ).fetchall()

        database = self.database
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
        migrate("hosting", "0005")
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(guards(db), before)
        migrate()
        with closing(sqlite3.connect(database)) as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertTrue(set(before) < set(guards(db)))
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

    def test_discovery_backfill_reversal_and_data_guards(self):
        self.migrate("hosting", "0005")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user
              (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility)
              VALUES(1,1,'legacy',1,'public'),(2,1,'copy',0,'private');
            INSERT INTO hosting_issue(id,repo_id,number,title,author_id,body,created_at,state)
              VALUES(2,1,2,'Second',1,'','2020-01-01','open'),(1,1,1,'First',1,'','2020-01-01','open');
            INSERT INTO hosting_issuecomment(issue_id,author_id,body,created_at)
              VALUES(1,1,'A','2020-01-01');
            INSERT INTO hosting_pull(id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
              VALUES(1,1,1,'PR',1,'','main','topic','2020-01-01',hex(randomblob(16)));
            INSERT INTO hosting_comment(pull_id,author_id,body,base_oid,head_oid,created_at,request_id)
              VALUES(1,1,'B','a','b','2020-01-01',hex(randomblob(16)));
            INSERT INTO hosting_reviewthread
              (id,pull_id,author_id,body,created_at,base_oid,head_oid,merge_base_oid,path,side,line,excerpt,state)
              VALUES(1,1,1,'C','2020-01-01','a','b','a','file','old',1,'line','open');
            INSERT INTO hosting_reply(thread_id,author_id,body,created_at)
              VALUES(1,1,'D','2020-01-01'),(1,1,'E','2019-12-31');
            """)
        for iteration in range(2):
            self.migrate()
            with closing(sqlite3.connect(self.database)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT DISTINCT visibility_version FROM hosting_repository"
                    ).fetchall(),
                    [(0,)],
                )
                rows = db.execute("""SELECT issue_id,issue_comment_id,pull_id,comment_id,thread_id,reply_id
                    FROM hosting_activity ORDER BY id""").fetchall()
                self.assertEqual(
                    [[i, value] for row in rows for i, value in enumerate(row) if value],
                    [[5, 2], [0, 1], [0, 2], [1, 1], [2, 1], [3, 1], [4, 1], [5, 1]],
                )
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            if iteration == 0:
                self.migrate("hosting", "0005")
        for table, insert in (
            ("alias", "(owner_id,name,repo_id) VALUES (1,'old',1)"),
            ("profile", "(user_id,bio) VALUES (1,'bio')"),
            ("star", "(repo_id,user_id) VALUES (1,1)"),
            ("project", "(repo_id,name) VALUES (1,'board')"),
            (
                "fork",
                "(target_id,source_id,owner_id,request_id,staging_id) VALUES (2,1,1,hex(randomblob(16)),hex(randomblob(16)))",
            ),
        ):
            with self.subTest(table=table), closing(sqlite3.connect(self.database)) as db:
                db.execute(f"INSERT INTO hosting_{table} {insert}")
                db.commit()
                for state in [0, 1] if table == "fork" else [0]:
                    db.execute("UPDATE hosting_repository SET ready=? WHERE id=2", (state,))
                    db.commit()
                    before = list(db.iterdump())
                    result = self.migrate("hosting", "0005", check=False)
                    self.assertIn(b"Removing discovery would discard", result.stderr)
                    self.assertEqual(list(db.iterdump()), before)
                db.execute(f"DELETE FROM hosting_{table}")
                db.commit()
