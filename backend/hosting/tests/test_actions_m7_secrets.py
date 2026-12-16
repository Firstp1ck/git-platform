"""M7g: encrypted Actions secrets, their key file, API, SQL rules and key rotation."""

import base64
import hashlib
import io
import json
import os
import tempfile
import threading
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

from cryptography.exceptions import InvalidTag
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.test import override_settings
from django.utils import timezone

from hosting.actions import secret_store
from hosting.errors import Problem
from hosting.models import (
    ActionEnvironment,
    ActionEnvironmentSecret,
    ActionSecret,
    ActionSettingsClock,
    Audit,
    Receipt,
)

from .test_actions_m7_environments import EnvironmentRunCase, add_user
from .test_reviews import key

PLAIN = "s3cr3t-deploy-token-7f2a"
K1 = bytes(range(32))
K2 = bytes(range(32, 64))


class SecretCase(EnvironmentRunCase):
    def setUp(self):
        super().setUp()
        self.key_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key_file = self.key_dir / "actions-secrets.json"
        self.write_keys("k1", {"k1": K1})
        self.enterContext(override_settings(ACTIONS_SECRET_KEYS=str(self.key_file)))
        self.secrets_url = f"{self.actions_url}/secrets"

    def write_keys(self, active, keys, *, mode=0o600, raw=None):
        body = raw if raw is not None else json.dumps(
            {"active": active, "keys": {k: base64.b64encode(v).decode() for k, v in keys.items()}}
        )
        self.key_file.write_text(body)
        self.key_file.chmod(mode)

    def put(self, name, value, version, client=None, request_id=None):
        return (client or self.owner).post(
            f"{self.secrets_url}/{name}",
            json.dumps({"request_id": request_id or key(), "value": value, "version": str(version)}),
            content_type="application/json",
        )

    def remove(self, name, version, client=None):
        return (client or self.owner).post(
            f"{self.secrets_url}/{name}/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )

    def env_url(self, name="production"):
        return f"{self.actions_url}/environments/{name}/secrets"

    def put_env(self, secret, value, version, client=None):
        return (client or self.owner).post(
            f"{self.env_url()}/{secret}",
            json.dumps({"request_id": key(), "value": value, "version": str(version)}),
            content_type="application/json",
        )

    def remove_env(self, secret, version):
        return self.owner.post(
            f"{self.env_url()}/{secret}/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def dump(self):
        return "\n".join(connection.connection.iterdump())

    def keys(self):
        return secret_store.load_keys()


class SecretApiTests(SecretCase):
    def test_administrators_write_and_delete_by_version_and_nobody_reads_values(self):
        created = self.ok(self.put("deploy_token", PLAIN, 0))
        self.assertEqual(created["name"], "DEPLOY_TOKEN")
        first = created["version"]
        self.error(self.put("Deploy_Token", "other", 0), 409, "actions_secret_conflict")
        replaced = self.ok(self.put("DEPLOY_TOKEN", PLAIN + "-2", first))
        self.assertGreater(replaced["version"], first)
        self.error(self.put("DEPLOY_TOKEN", "late", first), 409, "actions_secret_conflict")

        listed = self.member.get(self.secrets_url).json()["items"]
        self.assertEqual(
            [(s["name"], s["version"], s["updated_by"]) for s in listed], [("DEPLOY_TOKEN", replaced["version"], "lab")]
        )
        self.assertEqual(set(listed[0]), {"name", "version", "created_at", "updated_at", "updated_by"})
        # No route returns a value: the secret's own path only accepts writes.
        self.error(self.owner.get(f"{self.secrets_url}/DEPLOY_TOKEN"), 404, "not_found")

        row = ActionSecret.objects.get()
        self.assertEqual((row.key_id, len(bytes(row.nonce))), ("k1", 12))
        self.assertEqual(secret_store.decrypt(self.keys(), row), PLAIN + "-2")
        dump = self.dump()
        for needle in (PLAIN, PLAIN.encode().hex(), PLAIN.encode().hex().upper()):
            self.assertNotIn(needle, dump)

        self.error(self.remove("DEPLOY_TOKEN", first), 409, "actions_secret_conflict")
        self.assertEqual(self.ok(self.remove("deploy_token", replaced["version"])), {"name": "DEPLOY_TOKEN", "deleted": True})
        self.assertEqual(self.member.get(self.secrets_url).json()["items"], [])

        audit = list(Audit.objects.filter(action__contains="Actions secret").order_by("pk").values_list("action", "subject"))
        self.assertEqual(
            audit,
            [
                ("Create Actions secret", "DEPLOY_TOKEN"),
                ("Update Actions secret", "DEPLOY_TOKEN"),
                ("Delete Actions secret", "DEPLOY_TOKEN"),
            ],
        )

    def test_receipts_hold_a_keyed_digest_of_the_value(self):
        request_id = key()
        first = self.ok(self.put("TOKEN", PLAIN, 0, request_id=request_id))
        again = self.put("TOKEN", PLAIN, 0, request_id=request_id)
        self.assertEqual((again.status_code, again.json()), (200, first))
        self.error(self.put("TOKEN", "different", 0, request_id=request_id), 409, "request_id_conflict")

        receipt = Receipt.objects.get(request_id=request_id)
        self.assertNotIn(PLAIN, json.dumps(receipt.response))
        # Without the key, the plaintext's unkeyed digest does not match the stored one.
        unkeyed = hashlib.sha256(json.dumps({"value": PLAIN, "version": "0"}, sort_keys=True).encode()).hexdigest()
        self.assertNotEqual(receipt.payload_digest, unkeyed)
        keyed = secret_store.submission_digest_value(self.keys(), {"value": PLAIN, "version": "0"})
        self.assertEqual(
            receipt.payload_digest, hashlib.sha256(json.dumps(keyed, sort_keys=True).encode()).hexdigest()
        )
        # After a rotation the same retry no longer matches: it gets a conflict, never a false replay.
        self.write_keys("k2", {"k1": K1, "k2": K2})
        self.error(self.put("TOKEN", PLAIN, 0, request_id=request_id), 409, "request_id_conflict")

    def test_only_administrators_write_and_only_members_list(self):
        version = self.ok(self.put("SHARED", "v", 0))["version"]
        self.assertEqual(self.member.get(self.secrets_url).status_code, 200)
        self.error(self.put("SHARED", "w", version, client=self.member), 403, "forbidden")
        self.error(self.remove("SHARED", version, client=self.member), 403, "forbidden")
        self.assertEqual(add_user("sam").get(self.secrets_url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.secrets_url).status_code, 401)

    def test_names_and_values_follow_githubs_rules(self):
        for name in ("1ST", "GITHUB_SHA", "github_token"):
            self.error(self.put(name, "v", 0), 400, "invalid_input")
        self.assertEqual(self.put("has-dash", "v", 0).status_code, 404)
        self.error(self.put("EMPTY", "", 0), 400, "invalid_input")
        self.error(self.put("NUL", "a\u0000b", 0), 400, "invalid_input")
        self.assertEqual(self.put("WIDE", "€" * 16384, 0).status_code, 200)
        self.error(self.put("WIDER", "€" * 16384 + "x", 0), 400, "invalid_input")
        for version in ("-1", "01", "x"):
            self.error(self.put("SOME", "v", version), 400, "invalid_input")

    def test_a_repository_holds_at_most_100_secrets(self):
        keys = self.keys()
        now = timezone.now()
        ActionSettingsClock.objects.create(repo=self.repo_row, revision=1)
        rows = []
        for n in range(100):
            key_id, nonce, ciphertext = secret_store.encrypt(keys, "x", secret_store._aad("repository", self.repo_row.pk, 0, f"S{n}", 1))
            rows.append(
                ActionSecret(
                    repo=self.repo_row, name=f"S{n}", version=1, key_id=key_id, nonce=nonce, ciphertext=ciphertext,
                    updated_by=self.repo_row.owner, created_at=now, updated_at=now,
                )
            )
        ActionSecret.objects.bulk_create(rows)
        self.error(self.put("ONE_MORE", "x", 0), 409, "actions_secret_limit")
        # SQL holds the limit without the application.
        extra = rows[0]
        extra.pk, extra.name = None, "ONE_MORE"
        with self.assertRaises(IntegrityError), transaction.atomic():
            extra.save(force_insert=True)
        self.assertEqual(self.put("S7", "y", 1).status_code, 200)

    def test_writes_need_a_safe_complete_key_file(self):
        with override_settings(ACTIONS_SECRET_KEYS=""):
            self.error(self.put("TOKEN", PLAIN, 0), 503, "actions_secrets_unconfigured")
            self.assertEqual(self.member.get(self.secrets_url).status_code, 200)
        good = base64.b64encode(K1).decode()
        bad_files = {
            "group readable": dict(mode=0o640),
            "other readable": dict(mode=0o604),
            "not json": dict(raw="{"),
            "extra field": dict(raw=json.dumps({"active": "k1", "keys": {"k1": good}, "x": 1})),
            "active missing": dict(raw=json.dumps({"active": "k9", "keys": {"k1": good}})),
            "short key": dict(raw=json.dumps({"active": "k1", "keys": {"k1": base64.b64encode(b"x" * 31).decode()}})),
            "not base64": dict(raw=json.dumps({"active": "k1", "keys": {"k1": "*" * 44}})),
            "bad key id": dict(raw=json.dumps({"active": "K1", "keys": {"K1": good}})),
            "no keys": dict(raw=json.dumps({"active": "k1", "keys": {}})),
            "duplicate member": dict(raw=f'{{"active": "k1", "active": "k1", "keys": {{"k1": "{good}"}}}}'),
            "duplicate key id": dict(raw=f'{{"active": "k1", "keys": {{"k1": "{good}", "k1": "{good}"}}}}'),
            "deep nesting": dict(raw="[" * 30000 + "]" * 30000),
        }
        for label, options in bad_files.items():
            with self.subTest(label):
                self.write_keys("k1", {"k1": K1}, **options)
                self.error(self.put("TOKEN", PLAIN, 0), 503, "actions_secrets_key_file")
        self.write_keys("k1", {"k1": K1})
        link = self.key_dir / "link.json"
        link.symlink_to(self.key_file)
        inside = self.root / "keys.json"
        inside.write_bytes(self.key_file.read_bytes())
        inside.chmod(0o600)
        # Review round 2 (Sol, at 82b628a): a directory raised IsADirectoryError, not the 503.
        directory = self.key_dir / "dir.json"
        directory.mkdir(0o700)
        for label, path in (
            ("symlink", link),
            ("inside data", inside),
            ("relative", Path("keys.json")),
            ("absent", self.key_dir / "none"),
            ("directory", directory),
        ):
            with self.subTest(label), override_settings(ACTIONS_SECRET_KEYS=str(path)):
                self.error(self.put("TOKEN", PLAIN, 0), 503, "actions_secrets_key_file")
        # A FIFO without a writer must be refused at once, not block the write transaction.
        fifo = self.key_dir / "fifo.json"
        os.mkfifo(fifo, 0o600)
        outcome = []

        def load():
            try:
                secret_store.load_keys()
            except Problem as problem:
                outcome.append(problem.code)

        with override_settings(ACTIONS_SECRET_KEYS=str(fifo)):
            reader = threading.Thread(target=load, daemon=True)
            reader.start()
            reader.join(timeout=5)
        self.assertFalse(reader.is_alive(), "load_keys blocked on a FIFO")
        self.assertEqual(outcome, ["actions_secrets_key_file"])
        self.assertFalse(ActionSecret.objects.exists())
        self.assertFalse(Receipt.objects.filter(endpoint__startswith=self.secrets_url).exists())
        # A delete needs no key, so a secret whose key was lost can still be removed.
        version = self.ok(self.put("TOKEN", PLAIN, 0))["version"]
        with override_settings(ACTIONS_SECRET_KEYS=""):
            self.assertTrue(self.ok(self.remove("TOKEN", version))["deleted"])

    def test_ciphertext_only_decrypts_for_its_own_row_and_version(self):
        self.ok(self.put("FIRST", "one", 0))
        self.ok(self.put("SECOND", "two", 0))
        first, second = ActionSecret.objects.order_by("name")
        keys = self.keys()
        # A same-version update is a key rotation, which SQL allows; the moved ciphertext stays
        # bound to FIRST's identity and fails to decrypt as SECOND.
        ActionSecret.objects.filter(pk=second.pk).update(nonce=first.nonce, ciphertext=first.ciphertext)
        second.refresh_from_db()
        with self.assertRaises(InvalidTag):
            secret_store.decrypt(keys, second)
        stale = ActionSecret.objects.get(pk=first.pk)
        stale.version += 1
        with self.assertRaises(InvalidTag):
            secret_store.decrypt(keys, stale)
        self.assertEqual(secret_store.decrypt(keys, ActionSecret.objects.get(pk=first.pk)), "one")
        # Each part of the identity is bound: name, repository, and scope with environment.
        for change in ({"name": "OTHER"}, {"repo_id": first.repo_id + 1}):
            moved = ActionSecret.objects.get(pk=first.pk)
            for attribute, value in change.items():
                setattr(moved, attribute, value)
            with self.subTest(change=change), self.assertRaises(InvalidTag):
                secret_store.decrypt(keys, moved)
        as_environment = ActionEnvironmentSecret(
            **{f: getattr(first, f) for f in ("repo_id", "name", "version", "key_id", "nonce", "ciphertext")},
            environment_id=0,
        )
        with self.assertRaises(InvalidTag):
            secret_store.decrypt(keys, as_environment)


class EnvironmentSecretTests(SecretCase):
    def test_each_write_advances_the_environment_version(self):
        version = self.environment()
        self.error(self.put_env("TOKEN", PLAIN, version - 1), 409, "actions_environment_conflict")
        created = self.ok(self.put_env("token", PLAIN, version))
        self.assertEqual((created["name"], created["environment"]), ("TOKEN", "production"))
        self.assertGreater(created["version"], version)
        row = ActionEnvironmentSecret.objects.get()
        self.assertEqual(row.version, created["version"])
        self.assertEqual(ActionEnvironment.objects.get().version, created["version"])
        self.assertEqual(secret_store.decrypt(self.keys(), row), PLAIN)

        listed = self.member.get(self.env_url()).json()
        self.assertEqual(listed["version"], created["version"])
        self.assertEqual([(i["name"], i["version"]) for i in listed["items"]], [("TOKEN", created["version"])])
        self.error(self.owner.get(f"{self.env_url()}/TOKEN"), 404, "not_found")
        self.error(self.put_env("TOKEN", "x", created["version"], client=self.member), 403, "forbidden")

        replaced = self.ok(self.put_env("TOKEN", PLAIN + "-2", created["version"]))
        self.assertGreater(replaced["version"], created["version"])
        removed = self.ok(self.remove_env("TOKEN", replaced["version"]))
        self.assertGreater(removed["version"], replaced["version"])
        self.error(self.remove_env("TOKEN", removed["version"]), 404, "not_found")
        for needle in (PLAIN, PLAIN.encode().hex().upper()):
            self.assertNotIn(needle, self.dump())
        audit = list(Audit.objects.filter(action__contains="environment secret").order_by("pk").values_list("action", "subject"))
        self.assertEqual(
            audit,
            [
                ("Create Actions environment secret", "production TOKEN"),
                ("Update Actions environment secret", "production TOKEN"),
                ("Delete Actions environment secret", "production TOKEN"),
            ],
        )

    def test_a_secret_write_fails_jobs_waiting_on_the_environment(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.ok(self.put_env("TOKEN", PLAIN, version))
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )

    def test_an_environment_holds_at_most_100_secrets_and_deleting_it_deletes_them(self):
        version = self.environment()
        for n in range(100):
            version = self.ok(self.put_env(f"S{n}", "x", version))["version"]
        self.error(self.put_env("ONE_MORE", "x", version), 409, "actions_secret_limit")
        version = self.ok(self.put_env("S0", "y", version))["version"]
        resp = self.owner.post(
            f"{self.actions_url}/environments/production/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(ActionEnvironmentSecret.objects.exists())


class SecretRotationTests(SecretCase):
    def command(self, *args):
        out = io.StringIO()
        call_command("actions_secrets", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_rewrap_moves_secrets_to_the_active_key_and_keeps_versions(self):
        self.ok(self.put("A", "alpha", 0))
        self.ok(self.put("B", "beta", 0))
        env_version = self.ok(self.put_env("C", "gamma", self.environment()))["version"]
        before = {(r.name, r.version) for r in ActionSecret.objects.all()} | {
            (r.name, r.version) for r in ActionEnvironmentSecret.objects.all()
        }
        clock = ActionSettingsClock.objects.get(repo=self.repo_row).revision
        self.write_keys("k2", {"k1": K1, "k2": K2})
        self.assertEqual(self.command("status"), {"active": "k2", "keys": {"k1": 3}, "lost": []})

        self.assertEqual(self.command("rewrap", "--batch", "1"), {"rewrapped": 3, "missing_key": 0, "undecryptable": 0})
        after = {(r.name, r.version) for r in ActionSecret.objects.all()} | {
            (r.name, r.version) for r in ActionEnvironmentSecret.objects.all()
        }
        self.assertEqual(after, before)
        # A rotation is not a settings change: the clock and the environment's version stay.
        self.assertEqual(ActionSettingsClock.objects.get(repo=self.repo_row).revision, clock)
        self.assertEqual(ActionEnvironment.objects.get().version, env_version)
        self.assertEqual(self.command("status"), {"active": "k2", "keys": {"k2": 3}, "lost": []})
        self.assertEqual(self.command("rewrap"), {"rewrapped": 0, "missing_key": 0, "undecryptable": 0})

        # The old key can now leave the file.
        self.write_keys("k2", {"k2": K2})
        keys = self.keys()
        values = sorted(secret_store.decrypt(keys, r) for r in [*ActionSecret.objects.all(), *ActionEnvironmentSecret.objects.all()])
        self.assertEqual(values, ["alpha", "beta", "gamma"])

    def test_status_names_secrets_whose_key_is_lost_and_a_rewrite_recovers_them(self):
        version = self.ok(self.put("A", "alpha", 0))["version"]
        self.write_keys("k2", {"k2": K2})
        status = self.command("status")
        self.assertEqual(status["keys"], {"k1": 1})
        self.assertEqual([(s["scope"], s["name"], s["key_id"]) for s in status["lost"]], [("repository", "A", "k1")])
        self.assertEqual(self.command("rewrap"), {"rewrapped": 0, "missing_key": 1, "undecryptable": 0})
        # An administrator writes it again at its current version; no decryption is needed.
        self.ok(self.put("A", "alpha-new", version))
        self.assertEqual(self.command("status"), {"active": "k2", "keys": {"k2": 1}, "lost": []})

    def test_a_secret_that_does_not_decrypt_is_never_rewrapped(self):
        self.ok(self.put("A", "alpha", 0))
        row = ActionSecret.objects.get()
        tampered = bytes(row.ciphertext[:-1]) + bytes([row.ciphertext[-1] ^ 1])
        ActionSecret.objects.filter(pk=row.pk).update(ciphertext=tampered)
        self.write_keys("k2", {"k1": K1, "k2": K2})
        self.assertEqual(self.command("rewrap"), {"rewrapped": 0, "missing_key": 0, "undecryptable": 1})
        self.assertEqual(ActionSecret.objects.get().key_id, "k1")

    def test_commands_refuse_a_bad_key_file(self):
        self.write_keys("k1", {"k1": K1}, mode=0o644)
        with self.assertRaisesMessage(CommandError, "group or other"):
            self.command("status")
        with self.assertRaises(CommandError):
            self.command("rewrap", "--batch", "0")


class SecretSqlTests(SecretCase):
    def setUp(self):
        super().setUp()
        self.keys_ = self.keys()
        self.now = timezone.now()

    def crypto(self, name, version, scope="repository", env_id=0):
        key_id, nonce, ciphertext = secret_store.encrypt(
            self.keys_, "v", secret_store._aad(scope, self.repo_row.pk, env_id, name, version)
        )
        return {"key_id": key_id, "nonce": nonce, "ciphertext": ciphertext}

    def insert(self, **fields):
        row = dict(
            repo=self.repo_row, name="OK", version=1, updated_by=self.repo_row.owner,
            created_at=self.now, updated_at=self.now, **self.crypto("OK", 1),
        )
        with transaction.atomic():
            return ActionSecret.objects.create(**{**row, **fields})

    def test_repository_guards_hold_the_rules_without_the_application(self):
        # Without a clock no version is current.
        with self.assertRaises(IntegrityError):
            self.insert()
        ActionSettingsClock.objects.create(repo=self.repo_row, revision=1)
        for bad in (
            {"name": "lower"},
            {"name": "GITHUB_X"},
            {"name": "1ST"},
            {"version": 2},
            {"nonce": b"x" * 11},
            {"ciphertext": b"x" * 16},
            {"ciphertext": b"x" * 49169},
            {"key_id": ""},
            {"key_id": "K1"},
            {"key_id": "k" * 33},
            {"key_id": "k1\u0000" + "X" * 64},
            {"updated_at": self.now.replace(year=self.now.year + 1)},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                self.insert(**bad)
        # Text where the guards expect bytes, which Django itself would refuse to send.
        valid = self.crypto("OK", 1)
        for column in ("nonce", "ciphertext"):
            with self.subTest(text=column), self.assertRaises(IntegrityError), transaction.atomic():
                with connection.cursor() as cursor:
                    values = {**valid, column: "x" * len(valid[column])}
                    cursor.execute(
                        "INSERT INTO hosting_actionsecret (repo_id, name, version, key_id, nonce, ciphertext,"
                        " updated_by_id, created_at, updated_at) VALUES (%s, 'OK', 1, 'k1', %s, %s, %s, %s, %s)",
                        [self.repo_row.pk, values["nonce"], values["ciphertext"], self.repo_row.owner.pk, self.now, self.now],
                    )
        row = self.insert()
        with self.assertRaises(IntegrityError):
            self.insert()
        # SQLite REPLACE would delete the row without its delete trigger.
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT OR REPLACE INTO hosting_actionsecret (id, repo_id, name, version, key_id, nonce, ciphertext,"
                " updated_by_id, created_at, updated_at) SELECT id, repo_id, name, version, key_id, nonce, ciphertext,"
                " updated_by_id, created_at, updated_at FROM hosting_actionsecret WHERE id = %s",
                [row.pk],
            )

        def update(**fields):
            with transaction.atomic():
                ActionSecret.objects.filter(pk=row.pk).update(**fields)

        later = self.now.replace(year=self.now.year + 1)
        # A same-version update is a rotation: it may not touch the updater or update time.
        for bad in (
            {"updated_at": later},
            {"updated_by": add_user_row("sam")},
            {"name": "OTHER"},
            {"nonce": b"x"},
            {"key_id": "k1\u0000lower-OK"},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                update(**bad)
        update(**self.crypto("OK", 1))
        # A value write takes the clock's current revision.
        with self.assertRaises(IntegrityError):
            update(version=2, updated_at=later)
        ActionSettingsClock.objects.filter(repo=self.repo_row).update(revision=2)
        update(version=2, updated_at=later, **self.crypto("OK", 2))
        # A delete advances the clock.
        ActionSecret.objects.filter(pk=row.pk).delete()
        self.assertEqual(ActionSettingsClock.objects.get(repo=self.repo_row).revision, 3)

    def test_environment_guards_tie_the_version_to_the_environment(self):
        self.environment()
        env = ActionEnvironment.objects.get()
        revision = ActionSettingsClock.objects.get(repo=self.repo_row).revision

        def insert(**fields):
            row = dict(
                environment=env, repo=self.repo_row, name="OK", version=revision + 1, updated_by=self.repo_row.owner,
                created_at=self.now, updated_at=self.now, **self.crypto("OK", revision + 1, "environment", env.pk),
            )
            with transaction.atomic():
                return ActionEnvironmentSecret.objects.create(**{**row, **fields})

        for bad in (
            {"version": revision},
            {"version": revision + 2},
            {"name": "lower"},
            {"key_id": "K"},
            {"key_id": "k1\u0000X"},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                insert(**bad)
        row = insert()
        env.refresh_from_db()
        self.assertEqual(env.version, row.version)
        # A rotation keeps the environment's version, so waiting approvals stay valid.
        ActionEnvironmentSecret.objects.filter(pk=row.pk).update(**self.crypto("OK", row.version, "environment", env.pk))
        env.refresh_from_db()
        self.assertEqual(env.version, row.version)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSecret.objects.filter(pk=row.pk).update(version=row.version + 5)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSecret.objects.filter(pk=row.pk).update(key_id="k1\u0000X")
        ActionEnvironmentSecret.objects.filter(pk=row.pk).delete()
        env.refresh_from_db()
        self.assertGreater(env.version, row.version)

    def test_a_downgrade_is_refused_while_secrets_exist(self):
        migration = import_module("hosting.migrations.0045_actions_m7_secrets")
        editor = SimpleNamespace(connection=connection)
        migration.refuse_downgrade(apps, editor)
        self.ok(self.put("A", "alpha", 0))
        with self.assertRaises(IrreversibleError):
            migration.refuse_downgrade(apps, editor)


def add_user_row(name):
    from hosting.models import User

    add_user(name)
    return User.objects.get(username=name)

