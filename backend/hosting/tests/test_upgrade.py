import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .base import git


def store_unguarded(db, tables):
    """Store row 1 in each table with placeholder values, bypassing and then restoring its triggers.

    Upgrade tests use this for parent rows whose guards need a full Actions history. ``tables`` maps
    each table to the values its CHECK constraints need. Foreign keys point at row 1 of their parent,
    so tables must be listed parents first.
    """
    for table, given in tables.items():
        triggers = list(db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                                   (table,)))
        for name, _ in triggers:
            db.execute(f"DROP TRIGGER {name}")
        (schema,) = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        parents = {row[3] for row in db.execute(f"PRAGMA foreign_key_list('{table}')")}
        names, values = [], []
        for _, name, kind, required, default, primary in db.execute(f"PRAGMA table_info('{table}')"):
            if not required or default is not None or primary:
                continue
            kind = kind.lower()
            names.append(name)
            if name in given:
                values.append(given[name])
            elif name in parents:
                values.append(1)
            elif f'JSON_VALID("{name}")' in schema:
                values.append("[]")
            elif "datetime" in kind:
                values.append("2040-01-01 00:00:00")
            elif any(word in kind for word in ("int", "bool", "real", "decimal")):
                values.append(1)
            else:
                values.append("")
        db.execute(f"INSERT INTO {table}(id,{','.join(names)}) VALUES(1,{','.join('?' * len(names))})", values)
        for _, sql in triggers:
            db.execute(sql)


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
        # Start from the database location used by the pre-Hybrid releases.
        self.database.touch(mode=0o600)
        git(root, "init", "--bare", "--initial-branch=main", "repos/1.git")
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
        git(self.database.parent, "init", "--bare", "--initial-branch=main", "repos/2.git")
        for iteration in range(2):
            self.migrate("hosting", "0006")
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

    def test_landing_preflight_backfill_session_index_and_reversal(self):
        self.migrate("hosting", "0006")
        self.migrate("sessions")
        root = self.database.parent
        bare = root / "repos/1.git"
        git(root, "init", "--bare", "--initial-branch=main", "repos/2.git")
        pending = root / "repos/2.git"
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user
              (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'public',5),(2,1,'copy',0,'private',0),(3,1,'reserved',0,'private',0);
            INSERT INTO hosting_pull(id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
              VALUES(1,1,1,'PR',1,'','main','gone','2020-01-01',hex(randomblob(16)));
            INSERT INTO django_session VALUES('session','data','2040-01-01');
            """)
            original = list(db.iterdump())
            ref = "refs/git-platform/merges/123/result"
            tree = git(bare, "hash-object", "-t", "tree", "-w", os.devnull)
            git(bare, "update-ref", ref, tree)
            git(bare, "pack-refs", "--all")
            git(
                pending,
                "update-ref",
                "refs/git-platform",
                git(pending, "hash-object", "-t", "tree", "-w", os.devnull),
            )
            failure = self.migrate(check=False)
            self.assertIn(b"repository IDs [1, 2]", failure.stderr)
            self.assertEqual(original, list(db.iterdump()))
            self.assertEqual(git(bare, "rev-parse", ref), tree)
            git(bare, "update-ref", "-d", ref)
            git(pending, "update-ref", "-d", "refs/git-platform")
            (pending / "HEAD").rename(pending / "missing")
            self.assertIn(b"repository IDs [2]", self.migrate(check=False).stderr)
            (pending / "missing").rename(pending / "HEAD")
            bare.rename(root / "offline")
            self.assertIn(b"repository IDs [1]", self.migrate(check=False).stderr)
            (root / "offline").rename(bare)
            self.migrate()
            self.assertEqual(
                db.execute("SELECT pull_id,state,generation FROM hosting_pulllifecycle").fetchall(),
                [(1, "open", 1)],
            )
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertIn(
                "merge_session_lookup",
                db.execute(
                    "EXPLAIN QUERY PLAN SELECT session_key FROM django_session WHERE merge_session_digest='digest'"
                ).fetchone()[-1],
            )
            self.migrate("hosting", "0006")
            self.assertEqual(
                db.execute("SELECT * FROM django_session").fetchall(),
                [("session", "data", "2040-01-01")],
            )
            # Each migration commits independently. Test 0007's refusal at its own boundary.
            self.migrate("hosting", "0007")
            db.execute("UPDATE hosting_pulllifecycle SET state='closed'")
            db.commit()
            before = list(db.iterdump())
            self.assertIn(
                b"Removing landing would discard",
                self.migrate("hosting", "0006", check=False).stderr,
            )
            self.assertEqual(list(db.iterdump()), before)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_distribution_reverse_before_data_loss_and_reapply(self):
        self.migrate("hosting", "0007")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user
                (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                VALUES(1,1,'legacy',1,'private',7);
            INSERT INTO hosting_token(user_id,digest,scope) VALUES(1,lower(hex(randomblob(32))),'account');
            INSERT INTO hosting_issuance(id,user_id,identifier) VALUES(1,1,lower(hex(randomblob(16))));
            """)

            # Django retains content types and generated permissions after a clean reverse.
            def application():
                return [line for line in db.iterdump() if "hosting_" in line]

            before = application()
            self.migrate("hosting", "0012")
            self.migrate("hosting", "0007")
            self.assertEqual(application(), before)
            self.migrate("hosting", "0008")
            db.execute("""INSERT INTO hosting_packagetoken(user_id,repo_id,issuance_id,scope,digest)
                        VALUES(1,1,1,'publish',lower(hex(randomblob(32))))""")
            db.commit()

            def refused():
                state = list(db.iterdump())
                result = self.migrate("hosting", "0007", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Removing distribution would discard", result.stderr)
                self.assertEqual(list(db.iterdump()), state)
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

            refused()
            db.execute("DELETE FROM hosting_packagetoken")
            db.execute("""INSERT INTO hosting_release(author_id,repo_id,ref,oid,"commit",title,notes,created_at)
                        VALUES(1,1,'v1',lower(hex(randomblob(20))),lower(hex(randomblob(20))),'One','',CURRENT_TIMESTAMP)""")
            db.commit()
            refused()

    def test_automation_guard_and_empty_reversal(self):
        self.migrate("hosting", "0008")
        with closing(sqlite3.connect(self.database)) as db:

            def guards():
                return set(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))

            before = guards()
            self.migrate("hosting", "0012")
            self.assertLess(before, guards())
            self.migrate("hosting", "0008")
            self.assertEqual(guards(), before)
            # Django commits each reversal separately. Exercise 0009's refusal at its boundary.
            self.migrate("hosting", "0009")
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'private',7);
            INSERT INTO hosting_workflow(repo_id,author_id,name,version,enabled,created_at,definition,expanded)
              VALUES(1,1,'test',1,1,CURRENT_TIMESTAMP,
                '{"branch":"main","triggers":[],"interval":0,"steps":[{"name":"one","argv":["/usr/bin/true"],"seconds":1}]}',
                '[{"name":"one","argv":["/usr/bin/true"],"seconds":1}]');
            """)
            state = list(db.iterdump())
            result = self.migrate("hosting", "0008", check=False)
            self.assertIn(b"Removing automation would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), state)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_integrations_preserve_automation_and_refuse_loss_of_history(self):
        self.migrate("hosting", "0009")
        with closing(sqlite3.connect(self.database)) as db:

            def guards():
                return set(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))

            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'private',7);
            INSERT INTO hosting_workflow(repo_id,author_id,name,version,enabled,created_at,definition,expanded)
              VALUES(1,1,'test',1,1,CURRENT_TIMESTAMP,
                '{"branch":"main","triggers":["branch"],"interval":0,"steps":[{"name":"one","argv":["/usr/bin/true"],"seconds":1}]}',
                '[{"name":"one","argv":["/usr/bin/true"],"seconds":1}]');
            INSERT INTO hosting_run(repo_id,workflow_id,"trigger",ref,oid,actor_id,authority,created_at,status,steps,cancel_requested)
              VALUES(1,1,'branch','main',lower(hex(randomblob(20))),1,'automatic',CURRENT_TIMESTAMP,'waiting','[]',0);
            """)
            before = guards()
            old = db.execute("SELECT * FROM hosting_run").fetchall()
            self.migrate("hosting", "0012")
            self.assertLess(before, guards())
            self.assertEqual(db.execute("SELECT * FROM hosting_run").fetchall(), old)
            self.assertEqual(db.execute("SELECT * FROM hosting_runaudience").fetchall(), [])
            self.migrate("hosting", "0009")
            self.assertEqual(guards(), before)
            self.migrate("hosting", "0010")
            db.execute(
                "INSERT INTO hosting_contributionpolicy(repo_id,version,mode) VALUES (1,1,'allow')"
            )
            db.commit()
            snapshot = list(db.iterdump())
            result = self.migrate("hosting", "0009", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Removing integrations would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), snapshot)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_integrations_keep_noop_receipts_on_downgrade(self):
        self.migrate("hosting", "0010")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'private',7);
            INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
              VALUES(1,lower(hex(randomblob(16))),'/api/v1/repos/1/integrations/contribution-policy',
                     lower(hex(randomblob(32))),'{"ok":true}');
            """)
            snapshot = list(db.iterdump())
            result = self.migrate("hosting", "0009", check=False)
            self.assertIn(b"Removing integrations would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), snapshot)

    def test_advice_preserves_triggers_and_refuses_receipt_only_downgrade(self):
        self.migrate("hosting", "0010")
        with closing(sqlite3.connect(self.database)) as db:

            def guards():
                return set(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))

            before = guards()
            self.migrate("hosting", "0012")
            self.assertLess(before, guards())
            self.migrate("hosting", "0010")
            self.assertEqual(guards(), before)
            # Each migration commits independently. Check the refusal at 0011.
            self.migrate("hosting", "0011")
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'private',7);
            INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
              VALUES(1,lower(hex(randomblob(16))),'/api/v1/repos/1/advice-policy',
                     lower(hex(randomblob(32))),'{"ok":true}');
            """)
            snapshot = list(db.iterdump())
            result = self.migrate("hosting", "0010", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Removing advice would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), snapshot)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_personal_preflight_backfill_and_reversal(self):
        self.migrate("hosting", "0011")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'public',7),(2,1,'empty',1,'private',0),(3,1,'release',1,'public',0);
            INSERT INTO hosting_pull(id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
              VALUES(1,1,1,'PR',1,'','main','topic','2026-10-10 10:11:12',hex(randomblob(16)));
            INSERT INTO hosting_mergeattempt(id,generation,base_oid,head_oid,created_at,method,queued,
              status,target_ref,source_ref,session_digest,actor_id,pull_id)
              VALUES(1,1,lower(hex(randomblob(20))),lower(hex(randomblob(20))),CURRENT_TIMESTAMP,
              'merge',0,'waiting','refs/heads/main','refs/heads/topic',lower(hex(randomblob(32))),1,1);
            UPDATE hosting_mergeattempt SET status='publishing',candidate_oid=lower(hex(randomblob(20))),
              tree_oid=lower(hex(randomblob(20)));
            """)
            for status in ("publishing", "recovery_required"):
                with self.subTest(status=status):
                    snapshot = list(db.iterdump())
                    result = self.migrate(check=False)
                    self.assertIn(b"repository IDs [1]", result.stderr)
                    self.assertIn(b"reconcile_merges", result.stderr)
                    self.assertEqual(snapshot, list(db.iterdump()))
                    if status == "publishing":
                        db.execute(
                            "UPDATE hosting_mergeattempt SET status='recovery_required',reason='Interrupted'"
                        )
                        db.commit()
            db.executescript("""
            UPDATE hosting_mergeattempt SET status='merged',reason=NULL;
            INSERT INTO hosting_audit(repo_id,actor_id,action,subject,created_at)
              VALUES(1,1,'Merge pull request','verified','2026-10-11 10:11:12.123456');
            INSERT INTO hosting_release(repo_id,author_id,ref,oid,"commit",title,notes,created_at)
              VALUES(3,1,'v1',lower(hex(randomblob(20))),lower(hex(randomblob(20))),'First','','2026-10-10 10:11:12');
            """)

            def schema():
                return set(
                    db.execute(
                        "SELECT name,sql FROM sqlite_master WHERE type IN ('table','trigger','index')"
                    )
                )

            old = schema()
            self.migrate("hosting", "0012")
            self.assertEqual(
                db.execute(
                    "SELECT repo_id,at,kind FROM hosting_latestchange ORDER BY repo_id"
                ).fetchall(),
                [(1, "2026-10-11 10:11:12.123456", "merge"), (3, "2026-10-10 10:11:12", "release")],
            )
            self.migrate("hosting", "0011")
            self.assertEqual(old, schema())
            self.migrate("hosting", "0012")

            def refused():
                snapshot = list(db.iterdump())
                result = self.migrate("hosting", "0011", check=False)
                self.assertIn(b"Removing personal discovery would discard", result.stderr)
                self.assertEqual(snapshot, list(db.iterdump()))

            clean = self.enterContext(closing(sqlite3.connect(":memory:")))
            db.backup(clean)
            for table, sql in (
                (
                    "pendingreceive",
                    "INSERT INTO hosting_pendingreceive(repo_id,started) VALUES(1,CURRENT_TIMESTAMP)",
                ),
                (
                    "publicationstart",
                    "INSERT INTO hosting_publicationstart(attempt_id,started) VALUES(1,CURRENT_TIMESTAMP)",
                ),
                (
                    "receipt",
                    """INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
                    VALUES(1,lower(hex(randomblob(16))),'/api/v1/account/pins',
                    lower(hex(randomblob(32))),'{"ok":true}')""",
                ),
                (
                    "latestchange",
                    "INSERT INTO hosting_latestchange(repo_id,at,kind) VALUES(2,CURRENT_TIMESTAMP,'push')",
                ),
            ):
                with self.subTest(table=table):
                    db.execute(sql)
                    db.commit()
                    refused()
                    clean.backup(db)
            # Publication began before this discussion, but verification
            # happened later. Rebuilding from the audit would reorder them.
            db.executescript("""
            INSERT INTO hosting_issue(repo_id,number,title,author_id,body,created_at,state)
              VALUES(1,1,'Later',1,'','2026-10-12 10:11:12','open');
            INSERT INTO hosting_audit(repo_id,actor_id,action,subject,created_at)
              VALUES(1,1,'Merge pull request','verified late','2026-10-13 10:11:12');
            """)
            self.assertEqual(
                db.execute("SELECT kind FROM hosting_latestchange WHERE repo_id=1").fetchone(),
                ("issue",),
            )
            refused()
            db.execute(
                "UPDATE hosting_latestchange SET kind='merge', at='2026-10-13 10:11:12' WHERE repo_id=1"
            )
            db.execute("INSERT INTO hosting_pinversion(user_id,version) VALUES(1,2)")
            db.commit()
            refused()
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_community_preflight_trigger_roundtrip_and_noop_guard(self):
        self.migrate("hosting", "0012")
        bare = self.database.parent / "repos/1.git"
        tree = git(bare, "hash-object", "-t", "tree", "-w", os.devnull)
        evidence = "refs/git-platform/merges/1/result"
        collision = "refs/git-platform/proposals/1/1"
        git(bare, "update-ref", evidence, tree)
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
              VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
              VALUES(1,1,'legacy',1,'public',7);
            INSERT INTO hosting_pull(id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
              VALUES(1,1,1,'PR',1,'','main','gone','2026-12-01',hex(randomblob(16)));
            """)

            def schema():
                return dict(db.execute("SELECT name,sql FROM sqlite_master"))

            original = schema()

            def reject():
                before = list(db.iterdump())
                failure = self.migrate("hosting", "0013", check=False)
                self.assertIn(b"proposals", failure.stderr)
                self.assertIn(b"repository IDs [1]", failure.stderr)
                self.assertEqual(before, list(db.iterdump()))

            git(bare, "update-ref", collision, tree)
            reject()
            git(bare, "pack-refs", "--all")
            reject()
            git(bare, "update-ref", "-d", collision)
            path = bare / "refs/git-platform/proposals"
            path.parent.mkdir(exist_ok=True)
            path.symlink_to("missing")
            reject()
            path.unlink()
            path.mkdir(exist_ok=True)
            (path / "broken").write_text("invalid")
            reject()
            (path / "broken").unlink()
            self.migrate("hosting", "0013")
            upgraded = schema()
            self.assertEqual(
                {k for k in original if original[k] != upgraded[k]},
                {"lifecycle_transition", "initial_attempt"},
            )
            self.assertEqual(git(bare, "rev-parse", evidence), tree)
            self.migrate("hosting", "0012")
            self.assertEqual(schema(), original)
            self.migrate("hosting", "0013")
            self.assertEqual(schema(), upgraded)
            db.execute("""INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
              VALUES(1,lower(hex(randomblob(16))),'/api/v1/repos/1/community',lower(hex(randomblob(32))),'{"ok":true}')""")
            db.commit()
            before = list(db.iterdump())
            result = self.migrate("hosting", "0012", check=False)
            self.assertIn(b"Removing community would discard", result.stderr)
            self.assertEqual(before, list(db.iterdump()))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_hybrid_populated_roundtrip_and_unsafe_reversal(self):
        self.migrate("hosting", "0013")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
            VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
            INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
            VALUES(1,1,'legacy',1,'public',7),(2,1,'work',1,'private',3);
            """)

            def schema():
                return dict(db.execute("SELECT name,sql FROM sqlite_master"))

            original = schema()
            self.migrate("hosting", "0014")
            self.assertEqual(
                db.execute(
                    "SELECT repo_id,mode,version FROM hosting_repositorymode ORDER BY repo_id"
                ).fetchall(),
                [(1, "public", 1), (2, "private", 1)],
            )
            self.migrate("hosting", "0013")
            self.assertEqual(schema(), original)
            self.migrate("hosting", "0014")
            self.assertEqual(
                db.execute(
                    "SELECT visibility_version FROM hosting_repository ORDER BY id"
                ).fetchall(),
                [(7,), (3,)],
            )
            db.execute("""INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
                VALUES(1,lower(hex(randomblob(16))),'/api/v1/repositories',lower(hex(randomblob(32))),'{"id":1}')""")
            db.commit()
            before = list(db.iterdump())
            result = self.migrate("hosting", "0013", check=False)
            self.assertIn(b"Restore the offline backup", result.stderr)
            self.assertEqual(before, list(db.iterdump()))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_mirror_upgrade_roundtrip_and_receipt_guard(self):
        self.migrate("hosting", "0014")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                PRAGMA foreign_keys=ON;
                INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                VALUES(1,1,'legacy',1,'private',7);
            """)
            original = dict(db.execute("SELECT name,sql FROM sqlite_master"))
            self.migrate("hosting", "0015")
            self.assertEqual(
                db.execute("SELECT name,visibility_version FROM hosting_repository").fetchall(),
                [("legacy", 7)],
            )
            self.migrate("hosting", "0014")
            self.assertEqual(dict(db.execute("SELECT name,sql FROM sqlite_master")), original)
            self.migrate("hosting", "0015")
            db.execute("""INSERT INTO hosting_receipt(author_id,request_id,endpoint,payload_digest,response)
                VALUES(1,lower(hex(randomblob(16))),'/api/v1/repos/1/mirrors/4/remove',lower(hex(randomblob(32))),'{"ok":true}')""")
            db.commit()
            before = list(db.iterdump())
            result = self.migrate("hosting", "0014", check=False)
            self.assertIn(b"Restore the offline backup to remove repository mirrors", result.stderr)
            self.assertEqual(before, list(db.iterdump()))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_actions_m1_populated_upgrade_preserves_legacy_hybrid_and_guards(self):
        self.migrate("hosting", "0017")
        git(self.database.parent, "init", "--bare", "--initial-branch=main", "repos/2.git")
        space_id = "d" * 32
        sha = "a" * 64
        oid = "b" * 40
        claim = "c" * 32
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(f"""
                PRAGMA foreign_keys=ON;
                INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                VALUES(1,1,'legacy',1,'private',7),(2,1,'hybrid-repo',1,'private',3);
                UPDATE hosting_repositorymode SET mode='hybrid', store='{"e" * 32}', version=2 WHERE repo_id=2;
                INSERT INTO hosting_space(id,repo_id,name,version,sealed,provisioned)
                VALUES('{space_id}',2,'private-space',1,0,1);
                INSERT INTO hosting_workflow(id,repo_id,author_id,name,version,enabled,created_at,definition,expanded)
                VALUES(1,2,1,'native-art',1,1,CURRENT_TIMESTAMP,
                  '{{"branch":"main","triggers":["branch"],"interval":0,"steps":[{{"name":"pack","argv":["/usr/bin/true"],"seconds":1,"artifact":{{"filename":"out.txt","space":"{space_id}","version":1}}}}]}}',
                  '[{{"name":"pack","argv":["/usr/bin/true"],"seconds":1,"artifact":{{"filename":"out.txt","space":"{space_id}","version":1}}}}]');
                INSERT INTO hosting_run(id,repo_id,workflow_id,"trigger",ref,oid,actor_id,authority,created_at,status,steps,cancel_requested)
                VALUES(1,2,1,'branch','main','{oid}',1,'automatic',CURRENT_TIMESTAMP,'waiting','[]',0);
                UPDATE hosting_run SET status='running',claim='{claim}',started_at=CURRENT_TIMESTAMP WHERE id=1;
                INSERT INTO hosting_runartifact(run_id,step,filename,sha256,size,expires_at,purged,space_id)
                VALUES(1,'pack','out.txt','{sha}',12,'2040-01-01 00:00:00',0,'{space_id}');
            """)

            def triggers():
                return set(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))

            before_schema = dict(db.execute("SELECT name,sql FROM sqlite_master"))
            before_triggers = triggers()
            before_native = (
                db.execute("SELECT * FROM hosting_repository ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_repositorymode ORDER BY repo_id").fetchall(),
                db.execute("SELECT * FROM hosting_space ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_workflow ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_run ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_runartifact ORDER BY id").fetchall(),
            )

            self.migrate("hosting", "0018")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertLess(before_triggers, triggers())
            after_native = (
                db.execute("SELECT * FROM hosting_repository ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_repositorymode ORDER BY repo_id").fetchall(),
                db.execute("SELECT * FROM hosting_space ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_workflow ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_run ORDER BY id").fetchall(),
                db.execute("SELECT * FROM hosting_runartifact ORDER BY id").fetchall(),
            )
            self.assertEqual(after_native, before_native)

            # Native SQLite triggers still reject invalid mutations after 0018.
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE hosting_run SET status='waiting' WHERE id=1")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    f"""INSERT INTO hosting_runartifact(run_id,step,filename,sha256,size,expires_at,purged,space_id)
                        VALUES(1,'pack','bad.txt','{sha}',12,'2040-01-01 00:00:00',1,'{space_id}')"""
                )
            db.rollback()

            # Empty Actions tables allow clean round-trip back to 0017.
            self.migrate("hosting", "0017")
            self.assertEqual(dict(db.execute("SELECT name,sql FROM sqlite_master")), before_schema)
            self.migrate("hosting", "0018")

            # Populated ActionDefinition blocks downgrade without data loss.
            db.execute(
                f"""INSERT INTO hosting_actiondefinition
                    (repo_id,path,source_commit,root_sha256,graph_sha256,approval_fingerprint,
                     root_bytes,files,triggers,runner_pools,max_permissions,limits,engine_revision,created_at)
                    VALUES(1,'.github/workflows/ci.yml','{oid}','{sha}','{sha}','{sha}',
                           X'6f6e3a20707573680a','[]','["push"]','["ubuntu-latest"]','{{}}','{{}}','m1',CURRENT_TIMESTAMP)"""
            )
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0017", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Removing Actions tables would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_actions_m2_populated_upgrade_roundtrip_and_downgrade_guard(self):
        self.migrate("hosting", "0018")
        sha = "a" * 64
        oid = "b" * 40
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(f"""
                PRAGMA foreign_keys=ON;
                INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                VALUES(1,1,'legacy',1,'private',0);
                INSERT INTO hosting_actiondefinition
                    (id,repo_id,path,source_commit,root_sha256,graph_sha256,approval_fingerprint,
                     root_bytes,files,triggers,runner_pools,max_permissions,limits,engine_revision,created_at)
                VALUES(1,1,'.github/workflows/ci.yml','{oid}','{sha}','{sha}','{sha}',
                       X'6f6e3a20707573680a','[]','["push"]','["ubuntu-latest"]','{{}}','{{}}','m1',CURRENT_TIMESTAMP);
                INSERT INTO hosting_actionpolicy
                    (id,repo_id,path,version,enabled,definition_id,approval_fingerprint,
                     triggers,runner_pools,max_permissions,author_id,created_at)
                VALUES(1,1,'.github/workflows/ci.yml',1,1,1,'{sha}','["push"]','["ubuntu-latest"]','{{}}',1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_actionrun
                    (id,repo_id,number,event_key,event_name,path,source_commit,definition_id,policy_id,created_at)
                VALUES(1,1,1,'evt:1','push','.github/workflows/ci.yml','{oid}',1,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_actionattempt
                    (id,run_id,repo_id,attempt_number,admission_id,actor_id,original_owner_id,
                     trigger_kind,policy_id,policy_version,visibility_version,mode_version,
                     engine_revision,inputs,graph_digest,status,reason,diagnostics,created_at)
                VALUES(1,1,1,1,1,1,1,'automatic',1,1,0,1,'m1','{{}}','{sha}','pending','execution_disabled_m1','[]',CURRENT_TIMESTAMP);
            """)
            before_schema = dict(db.execute("SELECT name,sql FROM sqlite_master"))
            before_attempt = db.execute("SELECT id,status,reason FROM hosting_actionattempt").fetchall()

            self.migrate("hosting", "0019")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(
                db.execute("SELECT id,status,reason FROM hosting_actionattempt").fetchall(),
                before_attempt,
            )
            # M1 trigger rule (pending -> running blocked) still holds after 0019 rebuild
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE hosting_actionattempt SET status='running' WHERE id=1")
            db.rollback()

            # Empty M2 tables allow clean round-trip back to 0018 with exact schema/triggers restored
            self.migrate("hosting", "0018")
            self.assertEqual(dict(db.execute("SELECT name,sql FROM sqlite_master")), before_schema)
            self.migrate("hosting", "0019")

            # Populated ActionPool blocks downgrade without mutation
            db.execute(
                f"""INSERT INTO hosting_actionpool
                    (name,enabled,tenant,trust_class,labels,eligible_repos,image_digest,
                     protocol_version,egress_policy,max_concurrent_jobs,max_waiting_runs,
                     vcpus,memory_mib,swap_mib,pids_max,scratch_mib,log_bytes_max,
                     job_timeout_seconds,run_timeout_seconds,setup_timeout_seconds,
                     cleanup_timeout_seconds,policy_revision,created_at)
                    VALUES('linux-1',1,'default','standard','["ubuntu-latest"]','[1]','sha256:{sha}',
                           1,'deny',1,32,2,4096,0,512,16384,4194304,1800,7200,120,60,'{sha}',CURRENT_TIMESTAMP)"""
            )
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0018", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Removing Actions M2 execution tables would discard", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

            # Upgrade from 0019 -> 0020 (M3 events), verify empty roundtrip, then guard populated downgrade
            before_0020_schema = dict(db.execute("SELECT name,sql FROM sqlite_master"))
            self.migrate("hosting", "0020")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.migrate("hosting", "0019")
            self.assertEqual(dict(db.execute("SELECT name,sql FROM sqlite_master")), before_0020_schema)
            self.migrate("hosting", "0020")

            db.execute(
                """INSERT INTO hosting_actionevent
                   (repo_id,origin_op,occurrence,event_name,action,occurred_at,visibility_version,
                    mode_version,payload_schema,payload,ref,before_oid,after_oid,peeled_commit,
                    forced,head_oid,base_oid,is_gap,status,diagnostics,created_at)
                   VALUES(1,'receive:op1',0,'push','updated',CURRENT_TIMESTAMP,0,1,'v1','{}',
                          'refs/heads/main','','','',0,'','',0,'pending','[]',CURRENT_TIMESTAMP)"""
            )
            db.commit()
            before_m3_refusal = list(db.iterdump())
            res_m3 = self.migrate("hosting", "0019", check=False)
            self.assertNotEqual(res_m3.returncode, 0)
            self.assertIn(b"Cannot reverse 0020_actions_m3 while ActionEvent rows exist", res_m3.stderr)
            self.assertEqual(list(db.iterdump()), before_m3_refusal)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

            # Upgrade from 0020 -> 0021 (M4 bundles/grants/compat), verify empty roundtrip, then guard populated downgrade
            before_0021_schema = dict(db.execute("SELECT name,sql FROM sqlite_master"))
            self.migrate("hosting", "0021")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.migrate("hosting", "0020")
            self.assertEqual(dict(db.execute("SELECT name,sql FROM sqlite_master")), before_0021_schema)
            self.migrate("hosting", "0021")

            db.execute(
                f"""INSERT INTO hosting_actionbundle
                    (repository,subpath,requested_ref,ref_kind,resolved_commit,content_sha256,
                     runtime,license_name,archive_bytes,approved,created_at)
                    VALUES('actions/checkout','','v4','tag','{oid}','{sha}',
                           'node20','MIT',X'1f8b',1,CURRENT_TIMESTAMP)"""
            )
            db.commit()
            before_m4_refusal = list(db.iterdump())
            res_m4 = self.migrate("hosting", "0020", check=False)
            self.assertNotEqual(res_m4.returncode, 0)
            self.assertIn(b"Cannot reverse 0021_actions_m4 while ActionBundle rows exist", res_m4.stderr)
            self.assertEqual(list(db.iterdump()), before_m4_refusal)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_actions_m6_artifact_store_keeps_native_rows_and_guards(self):
        self.migrate("hosting", "0026")
        space_id = "d" * 32
        sha = "a" * 64
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(f"""
                PRAGMA foreign_keys=ON;
                INSERT INTO auth_user(id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                VALUES(1,1,'hybrid-repo',1,'private',3);
                UPDATE hosting_repositorymode SET mode='hybrid', store='{"e" * 32}', version=2 WHERE repo_id=1;
                INSERT INTO hosting_space(id,repo_id,name,version,sealed,provisioned)
                VALUES('{space_id}',1,'private-space',1,0,1);
                INSERT INTO hosting_workflow(id,repo_id,author_id,name,version,enabled,created_at,definition,expanded)
                VALUES(1,1,1,'native-art',1,1,CURRENT_TIMESTAMP,
                  '{{"branch":"main","triggers":["branch"],"interval":0,"steps":[{{"name":"pack","argv":["/usr/bin/true"],"seconds":1,"artifact":{{"filename":"out.txt","space":"{space_id}","version":1}}}}]}}',
                  '[{{"name":"pack","argv":["/usr/bin/true"],"seconds":1,"artifact":{{"filename":"out.txt","space":"{space_id}","version":1}}}}]');
                INSERT INTO hosting_run(id,repo_id,workflow_id,"trigger",ref,oid,actor_id,authority,created_at,status,steps,cancel_requested)
                VALUES(1,1,1,'branch','main','{"b" * 40}',1,'automatic',CURRENT_TIMESTAMP,'waiting','[]',0);
                UPDATE hosting_run SET status='running',claim='{"c" * 32}',started_at=CURRENT_TIMESTAMP WHERE id=1;
                INSERT INTO hosting_runartifact(id,run_id,step,filename,sha256,size,expires_at,purged,space_id)
                VALUES(41,1,'pack','out.txt','{sha}',12,'2040-01-01 00:00:00',0,'{space_id}');
            """)
            columns = "id,run_id,step,filename,sha256,size,expires_at,purged,space_id"

            def native():
                return db.execute(f"SELECT {columns} FROM hosting_runartifact ORDER BY id").fetchall()

            def triggers():
                return set(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))

            before_rows, before_triggers = native(), triggers()

            self.migrate("hosting", "0027")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(native(), before_rows)
            self.assertEqual(db.execute("SELECT reservation_id FROM hosting_runartifact").fetchall(), [(None,)])
            names = {name for name, _sql in triggers()}
            self.assertLessEqual(
                {"artifact_complete", "artifact_binding", "artifact_identity", "reservation_insert",
                 "reservation_transition", "reservation_keep"},
                names,
            )
            # The recreated native guards still hold.
            for sql in (
                f"""INSERT INTO hosting_runartifact(run_id,step,filename,sha256,size,expires_at,purged,space_id)
                    VALUES(1,'pack','out.txt','{sha}',12,'2040-01-01 00:00:00',1,'{space_id}')""",
                "UPDATE hosting_runartifact SET filename='renamed.txt' WHERE id=41",
                "UPDATE hosting_run SET status='success' WHERE id=1",
                f"""INSERT INTO hosting_runartifact(step,filename,sha256,size,expires_at,purged)
                    VALUES('','orphan','{sha}',12,'2040-01-01 00:00:00',0)""",
            ):
                with self.subTest(sql=sql.split()[0:3]), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
            db.rollback()

            # 0028 adds the primary-key REPLACE check to the binding and reverses to 0027's.
            def binding():
                return db.execute("SELECT sql FROM sqlite_master WHERE name='artifact_binding'").fetchone()[0]

            at_0027 = binding()
            self.migrate("hosting", "0028")
            self.assertIn("r.id=NEW.id", binding())
            self.assertEqual(native(), before_rows)
            self.migrate("hosting", "0027")
            self.assertEqual(binding(), at_0027)

            # Without Actions rows the migration reverses to the 0026 triggers and rows.
            self.migrate("hosting", "0026")
            self.assertEqual(native(), before_rows)
            self.assertEqual(triggers(), before_triggers)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.migrate("hosting", "0027")

            # A reservation blocks the downgrade without changing anything. The row bypasses its
            # guards and job reference, since only its presence matters here.
            db.executescript(f"""
                PRAGMA foreign_keys=OFF;
                DROP TRIGGER reservation_insert;
                INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)
                VALUES(1,999,'dist','{"f" * 32}',10,'open','2040-01-01 00:00:00','2040-01-02 00:00:00');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0026", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0027_actions_m6_artifact_store", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

    def test_actions_m6_artifact_rpc_roundtrip_and_downgrade_guard(self):
        self.migrate("hosting", "0028")
        with closing(sqlite3.connect(self.database)) as db:

            def schema():
                return set(db.execute(
                    "SELECT type,name,sql FROM sqlite_master WHERE tbl_name='hosting_artifactreservation'"
                ))

            def columns():
                return [row[1] for row in db.execute("PRAGMA table_info(hosting_artifactreservation)")]

            at_0028 = schema()
            self.assertIn("reservation_name", {name for _type, name, _sql in at_0028})

            # 0029 adds the block list, drops the per-job unique index for the attempt-wide name
            # trigger, and reverses to 0028's table, index and triggers.
            self.migrate("hosting", "0029")
            self.assertIn("blocks", columns())
            after = {name: sql for _type, name, sql in schema()}
            self.assertNotIn("reservation_name", after)
            self.assertIn("vj.attempt_id=nj.attempt_id", after["reservation_insert"])
            self.assertIn("NEW.blocks", after["reservation_transition"])
            self.migrate("hosting", "0028")
            self.assertNotIn("blocks", columns())
            self.assertEqual(schema(), at_0028)
            self.migrate("hosting", "0029")

            # A reservation blocks the downgrade without changing anything. The row bypasses its
            # guards and job reference, since only its presence matters here.
            db.executescript(f"""
                PRAGMA foreign_keys=OFF;
                DROP TRIGGER reservation_insert;
                INSERT INTO hosting_artifactreservation(repo_id,job_id,name,token,max_size,state,created_at,expires_at)
                VALUES(1,999,'dist','{"f" * 32}',10,'open','2040-01-01 00:00:00','2040-01-02 00:00:00');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0028", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0029_actions_m6_artifact_rpc", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

    def test_actions_m6_cache_roundtrip(self):
        self.migrate("hosting", "0029")
        with closing(sqlite3.connect(self.database)) as db:

            def schema():
                return set(db.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='hosting_cacheentry'"))

            self.assertEqual(schema(), set())
            self.migrate("hosting", "0030")
            names = {name for _type, name, _sql in schema()}
            self.assertLessEqual(
                {"cache_entry_insert", "cache_entry_transition", "cache_entry_keep", "cache_entry_live"}, names
            )
            # Caches are disposable: the downgrade drops the table, its index and triggers.
            self.migrate("hosting", "0029")
            self.assertEqual(schema(), set())
            self.migrate("hosting", "0030")

    def test_actions_m7_variables_roundtrip(self):
        self.migrate("hosting", "0030")
        with closing(sqlite3.connect(self.database)) as db:

            def schema():
                return set(db.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='hosting_actionvariable'"))

            self.assertEqual(schema(), set())
            self.migrate("hosting", "0031")
            names = {name for _type, name, _sql in schema()}
            self.assertLessEqual({"action_variable_insert", "action_variable_update"}, names)
            self.migrate("hosting", "0030")
            self.assertEqual(schema(), set())
            self.migrate("hosting", "0031")

            # Variables are user configuration: their presence blocks the downgrade unchanged. The
            # row satisfies the guards; only the user and repository references are skipped.
            db.executescript("""
                PRAGMA foreign_keys=OFF;
                INSERT INTO hosting_actionvariable(repo_id,updated_by_id,name,value,version,created_at,updated_at)
                VALUES(1,1,'DEPLOY_HOST','staging',1,'2040-01-01 00:00:00','2040-01-01 00:00:00');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0030", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0031_actions_m7_variables", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

    def test_actions_settings_clock_starts_above_every_issued_version(self):
        self.migrate("hosting", "0031")
        with closing(sqlite3.connect(self.database)) as db:
            # Repository 1 keeps one variable at version 2 after five audited writes, three of
            # them to a variable deleted since; repository 2 only ever had a deleted variable.
            writes = ",".join(
                f"({repo},NULL,'{action}','X','2040-01-01 00:00:00')"
                for repo, action in [
                    *[(1, "Create Actions variable"), (1, "Update Actions variable")] * 2,
                    (1, "Update Actions variable"),
                    (2, "Create Actions variable"),
                    (2, "Delete Actions variable"),
                ]
            )
            db.executescript(f"""
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1),(2,1,'two',1,'private',1);
                INSERT INTO hosting_audit(repo_id,actor_id,action,subject,created_at) VALUES {writes};
                INSERT INTO hosting_actionvariable(repo_id,updated_by_id,name,value,version,created_at,updated_at)
                VALUES(1,1,'KEPT','v',1,'2040-01-01 00:00:00','2040-01-01 00:00:00');
                UPDATE hosting_actionvariable SET version=2, value='w';
            """)
            db.commit()
            self.migrate("hosting", "0032")
            self.assertEqual(
                sorted(db.execute("SELECT repo_id, revision FROM hosting_actionsettingsclock")), [(1, 5), (2, 1)]
            )
            # The old version rule (+1) no longer holds; the clock's next revision does.
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE hosting_actionvariable SET version=3, value='x'")
            db.execute("UPDATE hosting_actionsettingsclock SET revision=6 WHERE repo_id=1")
            db.execute("UPDATE hosting_actionvariable SET version=6, value='x'")
            db.commit()

            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0031", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0032_actions_settings_clock", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DELETE FROM hosting_actionvariable")
            db.commit()
            self.migrate("hosting", "0031")
            self.assertEqual(
                list(db.execute("SELECT name FROM sqlite_master WHERE tbl_name='hosting_actionsettingsclock'")), []
            )

    def test_actions_environments_roundtrip_only_while_empty(self):
        self.migrate("hosting", "0033")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                INSERT INTO hosting_actionsettingsclock(repo_id,revision) VALUES(1,4);
            """)
            db.commit()
            self.migrate("hosting", "0034")
            row = (
                "INSERT INTO hosting_actionenvironment(repo_id,name,key,version,reviewers,wait_minutes,"
                "branch_policy,patterns,updated_by_id,created_at,updated_at)"
                " VALUES(1,'Prod','prod',{},'[1]',5,'all','[]',1,'2040-01-01 00:00:00','2040-01-01 00:00:00')"
            )
            # The version must be the clock's current revision.
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(row.format(5))
            db.execute(row.format(4))
            db.commit()

            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0033", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0034_actions_m7_environments", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DELETE FROM hosting_actionenvironment")
            db.commit()
            # The delete consumed a revision.
            self.assertEqual(list(db.execute("SELECT revision FROM hosting_actionsettingsclock")), [(5,)])
            self.migrate("hosting", "0033")
            self.assertEqual(
                list(db.execute("SELECT name FROM sqlite_master WHERE tbl_name LIKE 'hosting_actionenvironment%'")), []
            )
            self.migrate("hosting", "0035")
            # 0035 only swaps a trigger, so it reverses and reapplies cleanly.
            self.migrate("hosting", "0034")
            self.migrate("hosting", "0035")
            self.assertEqual(
                list(db.execute("SELECT count(*) FROM sqlite_master WHERE name='action_environment_gate_update'")),
                [(1,)],
            )

    def test_actions_environment_variables_roundtrip_only_while_empty(self):
        self.migrate("hosting", "0035")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                INSERT INTO hosting_actionsettingsclock(repo_id,revision) VALUES(1,4);
                INSERT INTO hosting_actionenvironment(repo_id,name,key,version,reviewers,wait_minutes,
                  branch_policy,patterns,updated_by_id,created_at,updated_at)
                  VALUES(1,'Prod','prod',4,'[]',0,'all','[]',1,'2040-01-01 00:00:00','2040-01-01 00:00:00');
            """)
            db.commit()
            self.migrate("hosting", "0036")
            db.execute(
                "INSERT INTO hosting_actionenvironmentvariable(environment_id,repo_id,name,value,updated_by_id,"
                "created_at,updated_at) VALUES(1,1,'TARGET','eu',1,'2040-01-01 00:00:00','2040-01-01 00:00:00')"
            )
            db.commit()
            # The insert advanced the clock and gave the environment that revision.
            self.assertEqual(list(db.execute("SELECT version FROM hosting_actionenvironment")), [(5,)])

            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0035", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0036_actions_m7_environment_variables", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DELETE FROM hosting_actionenvironmentvariable")
            db.commit()
            self.assertEqual(list(db.execute("SELECT version FROM hosting_actionenvironment")), [(6,)])
            self.migrate("hosting", "0035")
            self.assertEqual(
                list(
                    db.execute(
                        "SELECT name FROM sqlite_master WHERE tbl_name IN "
                        "('hosting_actionenvironmentvariable', 'hosting_actionenvironmentsnapshot')"
                    )
                ),
                [],
            )
            self.migrate("hosting", "0037")
            # 0037 only swaps a trigger, so it reverses and reapplies cleanly.
            self.migrate("hosting", "0036")
            self.migrate("hosting", "0037")

    def test_actions_deployments_roundtrip_only_while_empty(self):
        self.migrate("hosting", "0038")
        names = (
            "SELECT name FROM sqlite_master WHERE tbl_name='hosting_actiondeployment' AND type='trigger' "
            "ORDER BY name"
        )
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(
                [name for (name,) in db.execute(names)],
                ["action_deployment_insert", "action_deployment_keep", "action_deployment_update"],
            )
            # The guards need a waiting gated job; this checks only the downgrade, so it removes
            # the insert guard to store one row.
            db.executescript("""
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                DROP TRIGGER action_deployment_insert;
                INSERT INTO hosting_actiondeployment(id,repo_id,job_id,gate_id,environment_pk,environment_name,
                  environment_key,revision,digest,sha,ref,actor_id,url,created_at)
                  VALUES(1,1,1,1,1,'Prod','prod',1,'',
                  'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','refs/heads/main',1,'','2040-01-01 00:00:00');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0037", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0038_actions_m7_deployments", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.executescript("""
                DROP TRIGGER action_deployment_keep;
                DELETE FROM hosting_actiondeployment;
                CREATE TRIGGER action_deployment_insert BEFORE INSERT ON hosting_actiondeployment
                  BEGIN SELECT RAISE(ABORT,'action_deployment_insert'); END;
                CREATE TRIGGER action_deployment_keep BEFORE DELETE ON hosting_actiondeployment
                  BEGIN SELECT RAISE(ABORT,'action_deployment_keep'); END;
            """)
            db.commit()
            self.migrate("hosting", "0037")
            self.assertEqual(
                list(
                    db.execute(
                        "SELECT name FROM sqlite_master WHERE tbl_name='hosting_actiondeployment' "
                        "OR name LIKE 'action_deployment%'"
                    )
                ),
                [],
            )
            self.migrate("hosting", "0038")
            self.assertEqual(len(list(db.execute(names))), 3)
            self.assertEqual(
                len(list(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'action_deployment_status%'"))),
                3,
            )

    def test_actions_deployment_status_trigger_binds_the_posting_job_and_reverses(self):
        trigger = "SELECT sql FROM sqlite_master WHERE name='action_deployment_status_insert'"
        self.migrate("hosting", "0039")
        with closing(sqlite3.connect(self.database)) as db:
            (sql,) = db.execute(trigger).fetchone()
            self.assertIn("pj.id=NEW.job_id", sql)
            # 0039 only swaps a trigger, so it reverses to 0038's and reapplies cleanly.
            self.migrate("hosting", "0038")
            (sql,) = db.execute(trigger).fetchone()
            self.assertNotIn("NEW.job_id", sql)
            self.assertIn("a.run_id=NEW.run_id", sql)
            self.migrate("hosting", "0039")
            (sql,) = db.execute(trigger).fetchone()
            self.assertIn("pa.run_id=NEW.run_id", sql)

    def test_actions_requirements_roundtrip_only_while_empty(self):
        self.migrate("hosting", "0040")
        names = (
            "SELECT name FROM sqlite_master WHERE type='trigger' AND "
            "(tbl_name='hosting_actionrequirements' OR name LIKE 'actions_policy_%') ORDER BY name"
        )
        expected = [
            "actions_policy_identity",
            "actions_policy_replace",
            "actions_requirements_insert",
            "actions_requirements_update",
        ]
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([name for (name,) in db.execute(names)], expected)
            # The insert guard needs a protected rule and an Actions policy; this checks only the
            # downgrade, so it removes the guard to store one row.
            db.executescript("""
                DROP TRIGGER actions_requirements_insert;
                INSERT INTO hosting_actionrequirements(policy_id, jobs)
                  VALUES(1, '[{"path":".github/workflows/ci.yml","job":"test"}]');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0039", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0040_actions_m8_requirements", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.executescript("""
                DELETE FROM hosting_actionrequirements;
                CREATE TRIGGER actions_requirements_insert BEFORE INSERT ON hosting_actionrequirements
                  BEGIN SELECT RAISE(ABORT,'actions_requirements_insert'); END;
            """)
            db.commit()
            self.migrate("hosting", "0039")
            self.assertEqual(list(db.execute(names)), [])
            self.assertEqual(
                list(db.execute("SELECT name FROM sqlite_master WHERE name='hosting_actionrequirements'")), []
            )
            self.migrate("hosting", "0040")
            self.assertEqual([name for (name,) in db.execute(names)], expected)

    def test_actions_queue_migration_keeps_event_triggers_and_reverses_only_while_unused(self):
        self.migrate("hosting", "0042")
        triggers = (
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='hosting_actionevent' ORDER BY name"
        )
        event = """
            INSERT INTO hosting_actionevent(repo_id, origin_op, occurrence, event_name, action, occurred_at,
              visibility_version, mode_version, payload_schema, payload, ref, before_oid, after_oid,
              peeled_commit, forced, head_oid, base_oid, is_gap, status, diagnostics, created_at)
            VALUES(1, ?, 0, 'merge_group', 'checks_requested', '2026-01-01', 0, 0, 'v1', '{}', '', '', '',
              '', 0, '', '', 0, 'pending', '[]', '2026-01-01')"""
        kept = ["action_event_immutable", "actions_keep_actionevent"]
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([name for (name,) in db.execute(triggers)], kept)
            self.assertIn("'merge_group'", db.execute(
                "SELECT sql FROM sqlite_master WHERE name='hosting_actionevent'").fetchone()[0])
            db.execute(event, ["queue:1"])
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0041", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0042_actions_m8_queue", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            # Events cannot be deleted, so the guard is lifted to empty the table for the downgrade.
            db.executescript("""
                DROP TRIGGER actions_keep_actionevent;
                DELETE FROM hosting_actionevent;
                CREATE TRIGGER actions_keep_actionevent BEFORE DELETE ON hosting_actionevent
                  BEGIN SELECT RAISE(ABORT, 'actions_keep_actionevent'); END;
            """)
            db.commit()
            self.migrate("hosting", "0041")
            self.assertEqual([name for (name,) in db.execute(triggers)], kept)
            self.assertNotIn("queue", [row[1] for row in db.execute("PRAGMA table_info(hosting_actionrequirements)")])
            self.assertEqual(
                list(db.execute("SELECT name FROM sqlite_master WHERE name='hosting_mergecandidate'")), []
            )
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(event, ["queue:2"])
            db.rollback()
            self.migrate("hosting", "0042")
            self.assertEqual([name for (name,) in db.execute(triggers)], kept)

    def test_actions_fork_approvals_reverse_only_while_empty(self):
        self.migrate("hosting", "0043")
        triggers = (
            "SELECT name FROM sqlite_master WHERE type='trigger' AND "
            "(tbl_name='hosting_actionforkapproval' OR name='action_event_fork_approval') ORDER BY name"
        )
        expected = [
            "action_event_fork_approval",
            "fork_approval_immutable",
            "fork_approval_insert",
            "fork_approval_keep",
        ]
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual([name for (name,) in db.execute(triggers)], expected)
            # The insert guard needs a current fork revision; this checks only the downgrade, so it
            # removes the guard to store one row.
            db.executescript("""
                DROP TRIGGER fork_approval_insert;
                INSERT INTO hosting_actionforkapproval(repo_id, pull_id, revision_id, approver_id, created_at)
                  VALUES(1, 1, 1, 1, '2026-01-01');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0042", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0043_actions_m8_forks", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.executescript("""
                DROP TRIGGER fork_approval_keep;
                DELETE FROM hosting_actionforkapproval;
                CREATE TRIGGER fork_approval_keep BEFORE DELETE ON hosting_actionforkapproval
                  BEGIN SELECT RAISE(ABORT,'fork_approval_keep'); END;
                CREATE TRIGGER fork_approval_insert BEFORE INSERT ON hosting_actionforkapproval
                  BEGIN SELECT RAISE(ABORT,'fork_approval_insert'); END;
            """)
            db.commit()
            self.migrate("hosting", "0042")
            self.assertEqual(list(db.execute(triggers)), [])
            self.assertEqual(
                list(db.execute("SELECT name FROM sqlite_master WHERE name='hosting_actionforkapproval'")), []
            )
            self.migrate("hosting", "0043")
            self.assertEqual([name for (name,) in db.execute(triggers)], expected)

    def test_actions_requirements_grammar_guard_applies_and_reverses(self):
        self.migrate("hosting", "0040")
        sql = (
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'actions_requirements_%' ORDER BY name"
        )
        with closing(sqlite3.connect(self.database)) as db:
            before = list(db.execute(sql))
            self.migrate("hosting", "0041")
            after = list(db.execute(sql))
            self.assertEqual([name for name, _ in after], [name for name, _ in before])
            for (_, old), (_, new) in zip(before, after, strict=True):
                self.assertNotIn("'//'", old)
                self.assertIn("instr(json_extract(e.value, '$.job'), '//')", new)
            self.migrate("hosting", "0040")
            self.assertEqual(list(db.execute(sql)), before)

    def test_actions_deployment_requests_keep_environment_guards_and_reverse_only_while_unused(self):
        triggers = (
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
            "('hosting_actionenvironment', 'hosting_actionenvironmentsnapshot') ORDER BY name"
        )
        columns = "SELECT name FROM pragma_table_info('hosting_actionenvironment') WHERE name LIKE 'receiver%'"
        environment = (
            "INSERT INTO hosting_actionenvironment(repo_id,name,key,version,reviewers,wait_minutes,"
            "branch_policy,patterns,updated_by_id,created_at,updated_at{}) VALUES(1,'{}','{}',{},'[]',0,"
            "'all','[]',1,'2040-01-01 00:00:00','2040-01-01 00:00:00'{})"
        )
        self.migrate("hosting", "0047")
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(
                """
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                INSERT INTO hosting_actionsettingsclock(repo_id,revision) VALUES(1,4);
                """
                + environment.format("", "Prod", "prod", 4, "")
                + ";"
            )
            db.commit()
            before = dict(db.execute(triggers))

            # Columns are added in place, so the environment's existing guards survive.
            self.migrate("hosting", "0048")
            after = dict(db.execute(triggers))
            for name, sql in before.items():
                if name != "action_environment_snapshot_insert":
                    self.assertEqual(after.get(name), sql, name)
            self.assertIn("receiver", after["action_environment_snapshot_insert"])
            self.assertLessEqual(
                {"action_environment_receiver_insert", "action_environment_receiver_update"}, set(after)
            )
            self.assertEqual(list(db.execute("SELECT receiver FROM hosting_actionenvironment")), [(None,)])
            (revision,) = db.execute("SELECT revision FROM hosting_actionsettingsclock").fetchone()
            receiver = (",receiver,receiver_generation,receiver_revision", ",'builds',2,'" + "a" * 64 + "'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "action_environment_receiver_insert"):
                db.execute(environment.format(receiver[0], "Stage", "stage", revision, receiver[1].upper()))

            # A request is durable history of a possible external effect.
            db.executescript("""
                DROP TRIGGER action_deployment_request_insert;
                INSERT INTO hosting_actiondeploymentrequest(id,repo_id,deployment_id,environment_pk,
                  environment_key,destination,destination_generation,destination_revision,body,state,
                  attempt_count,reason,created_at)
                  VALUES(1,1,1,1,'prod','builds',2,'','{}','pending',0,'','2040-01-01 00:00:00');
            """)
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0047", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0048_actions_m7_deployment_requests", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)
            db.executescript("""
                DROP TRIGGER action_deployment_request_keep;
                DELETE FROM hosting_actiondeploymentrequest;
                CREATE TRIGGER action_deployment_request_insert BEFORE INSERT ON hosting_actiondeploymentrequest
                  BEGIN SELECT RAISE(ABORT,'action_deployment_request_insert'); END;
                CREATE TRIGGER action_deployment_request_keep BEFORE DELETE ON hosting_actiondeploymentrequest
                  BEGIN SELECT RAISE(ABORT,'action_deployment_request_keep'); END;
            """)
            db.commit()

            # A configured receiver would be dropped silently by the downgrade.
            db.execute(environment.format(receiver[0], "Stage", "stage", revision, receiver[1]))
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0047", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0048_actions_m7_deployment_requests", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DELETE FROM hosting_actionenvironment WHERE key='stage'")
            db.commit()
            self.migrate("hosting", "0047")
            self.assertEqual(list(db.execute(columns)), [])
            self.assertEqual(dict(db.execute(triggers)), before)
            self.assertEqual(
                list(
                    db.execute(
                        "SELECT name FROM sqlite_master WHERE tbl_name LIKE 'hosting_actiondeployment%' "
                        "AND tbl_name != 'hosting_actiondeployment' AND tbl_name NOT LIKE 'hosting_actiondeploymentstatus%'"
                        " OR name LIKE 'action_deployment_request%' OR name LIKE 'action_deployment_attempt%'"
                        " OR name='action_job_deployment_request'"
                    )
                ),
                [],
            )
            self.migrate("hosting", "0048")
            self.assertEqual(len(list(db.execute(columns))), 3)

    def test_actions_deployment_reconciliation_keeps_ledger_history_and_reverses_only_while_unused(self):
        triggers = (
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
            "('hosting_actiondeploymentrequest', 'hosting_actiondeploymentattempt', 'hosting_actionjob', "
            "'hosting_actionenvironment', 'hosting_actionenvironmentsnapshot') ORDER BY name"
        )
        columns = "SELECT name FROM pragma_table_info('hosting_actiondeploymentattempt') WHERE name LIKE 'check%'"
        self.migrate("hosting", "0048")
        with closing(sqlite3.connect(self.database)) as db:
            before = dict(db.execute(triggers))
            # An attempt recorded under 0048, written past its guards as restored data would be. The
            # forward migration checks every foreign key, so the deployment's parents exist too.
            db.executescript(
                """
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                """
            )
            store_unguarded(db, {
                "hosting_actionpool": {"trust_class": "standard", "egress_policy": "deny", "swap_mib": 0},
                "hosting_actionrun": {},
                "hosting_actionattempt": {"status": "running", "trigger_kind": "manual"},
                "hosting_actionjob": {"status": "succeeded", "conclusion": "success"},
                "hosting_actionenvironmentgate": {"status": "approved"},
                "hosting_actiondeployment": {},
            })
            guarded = [
                name for name in before
                if name.startswith(("action_deployment_request_", "action_deployment_attempt_"))
                and name.endswith(("_insert", "_start"))
            ]
            for name in guarded:
                db.execute(f"DROP TRIGGER {name}")
            db.executescript(
                """
                INSERT INTO hosting_actiondeploymentrequest(id,repo_id,deployment_id,environment_pk,
                  environment_key,destination,destination_generation,destination_revision,body,state,
                  attempt_count,reason,created_at)
                  VALUES(1,1,1,1,'prod','builds',2,'','{}','unresolved',1,'','2040-01-01 00:00:00');
                INSERT INTO hosting_actiondeploymentattempt(id,request_id,number,started_at,finished_at,outcome)
                  VALUES(1,1,1,'2040-01-01 00:00:00','2040-01-01 00:00:01','timeout');
                """
            )
            for name in guarded:
                db.execute(before[name])
            db.commit()

            # The columns are added in place: the attempt keeps its row and the other guards survive.
            self.migrate("hosting", "0049")
            after = dict(db.execute(triggers))
            replaced = {
                "action_deployment_request_update",
                "action_deployment_attempt_insert",
                "action_deployment_attempt_update",
                "action_deployment_attempt_finish",
            }
            for name, sql in before.items():
                if name not in replaced:
                    self.assertEqual(after.get(name), sql, name)
            for name in replaced - {"action_deployment_attempt_finish"}:
                self.assertIn("check_outcome", after[name], name)
            self.assertIn("UPDATE OF outcome", after["action_deployment_attempt_finish"])
            self.assertIn("action_deployment_attempt_check", after)
            self.assertEqual(
                list(db.execute("SELECT outcome, checks, checked_at, check_outcome, check_status "
                                "FROM hosting_actiondeploymentattempt")),
                [("timeout", 0, None, "", None)],
            )

            # A recorded check is history 0048 cannot hold.
            db.execute("DROP TRIGGER action_deployment_attempt_update")
            db.execute("UPDATE hosting_actiondeploymentattempt SET checks=1")
            db.execute(after["action_deployment_attempt_update"])
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0048", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0049_actions_m7_deployment_reconciliation", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DROP TRIGGER action_deployment_attempt_update")
            db.execute("UPDATE hosting_actiondeploymentattempt SET checks=0")
            db.execute(after["action_deployment_attempt_update"])
            db.commit()
            self.migrate("hosting", "0048")
            self.assertEqual(list(db.execute(columns)), [])
            self.assertEqual(dict(db.execute(triggers)), before)
            self.assertEqual(
                list(db.execute("SELECT id, outcome FROM hosting_actiondeploymentattempt")), [(1, "timeout")]
            )
            self.migrate("hosting", "0049")
            self.assertEqual(len(list(db.execute(columns))), 4)

    def test_actions_artifact_dependencies_keep_earlier_triggers_and_reverse_only_while_empty(self):
        triggers = "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
        table = "SELECT name FROM sqlite_master WHERE type='table' AND name='hosting_actionartifactdependency'"
        self.migrate("hosting", "0049")
        with closing(sqlite3.connect(self.database)) as db:
            before = dict(db.execute(triggers))
            self.migrate("hosting", "0050")
            after = dict(db.execute(triggers))
            # A new table only: every earlier trigger is unchanged, and no dependency is guessed.
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertEqual(
                set(after) - set(before),
                {
                    "action_artifact_dependency_insert",
                    "action_artifact_dependency_keep",
                    "action_artifact_dependency_delete",
                },
            )
            self.assertEqual(list(db.execute("SELECT count(*) FROM hosting_actionartifactdependency")), [(0,)])

            # A recorded read is history 0049 cannot hold.
            db.executescript(
                """
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1);
                """
            )
            store_unguarded(db, {
                "hosting_actionpool": {"trust_class": "standard", "egress_policy": "deny", "swap_mib": 0},
                "hosting_actionrun": {},
                "hosting_actionattempt": {"status": "running", "trigger_kind": "manual"},
                "hosting_actionjob": {"status": "running"},
                "hosting_artifactreservation": {"token": "a" * 32, "state": "open"},
            })
            artifact_triggers = list(db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='hosting_runartifact'"
            ))
            for name, _ in artifact_triggers:
                db.execute(f"DROP TRIGGER {name}")
            db.execute(
                "INSERT INTO hosting_runartifact(id,reservation_id,step,filename,sha256,size,expires_at,purged)"
                " VALUES(1,1,'','dist',?,1,'2040-01-01 00:00:00',1)",
                ("0" * 64,),
            )
            for _, sql in artifact_triggers:
                db.execute(sql)
            store_unguarded(db, {"hosting_actionartifactdependency": {}})
            db.commit()
            before_refusal = list(db.iterdump())
            result = self.migrate("hosting", "0049", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0050_actions_m5_artifact_dependencies", result.stderr)
            self.assertEqual(list(db.iterdump()), before_refusal)

            db.execute("DROP TRIGGER action_artifact_dependency_delete")
            db.execute("DELETE FROM hosting_actionartifactdependency")
            db.execute(after["action_artifact_dependency_delete"])
            db.commit()
            self.migrate("hosting", "0049")
            self.assertEqual(list(db.execute(table)), [])
            self.assertEqual(dict(db.execute(triggers)), before)
            self.migrate("hosting", "0050")
            self.assertEqual(dict(db.execute(triggers)), after)

    def test_actions_source_approvals_preserve_triggers_and_refuse_history_loss(self):
        triggers = "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
        self.migrate("hosting", "0050")
        with closing(sqlite3.connect(self.database)) as db:
            before = dict(db.execute(triggers))
            self.migrate("hosting", "0051")
            after = dict(db.execute(triggers))
            self.assertEqual({k: v for k, v in after.items() if k in before}, before)
            self.assertEqual(
                set(after) - set(before),
                {"action_source_insert", "action_source_update", "action_source_delete"},
            )
            self.migrate("hosting", "0050")
            self.assertEqual(dict(db.execute(triggers)), before)
            self.assertIsNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name='hosting_actionsourceapproval'"
            ).fetchone())
            self.migrate("hosting", "0051")
            self.assertEqual(dict(db.execute(triggers)), after)
            db.executescript(
                """
                INSERT INTO auth_user
                  (id,username,password,is_superuser,first_name,last_name,email,is_staff,is_active,date_joined)
                  VALUES(1,'lab','!',0,'','','',0,1,CURRENT_TIMESTAMP);
                INSERT INTO hosting_repository(id,owner_id,name,ready,visibility,visibility_version)
                  VALUES(1,1,'one',1,'private',1),(2,1,'two',1,'private',1);
                """
            )
            store_unguarded(db, {
                "hosting_actiondefinition": {},
                "hosting_actionpolicy": {"enabled": 1},
            })
            db.execute(
                """INSERT INTO hosting_actionsourceapproval
                   (source_repo_id,consumer_repo_id,source_owner_id,consumer_owner_id,
                    source_visibility_version,consumer_visibility_version,source_mode_version,
                    consumer_mode_version,policy_id,source_commit,offered_at)
                   VALUES(2,1,1,1,1,1,1,1,1,?,CURRENT_TIMESTAMP)""",
                ("a" * 40,),
            )
            db.commit()
            saved = list(db.iterdump())
            result = self.migrate("hosting", "0050", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot reverse 0051_actions_source_approvals", result.stderr)
            self.assertEqual(list(db.iterdump()), saved)
