import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from django.db import IntegrityError, connection, transaction
from django.test import override_settings

from hosting.git import GitTimeout
from hosting.models import (
    Activity,
    Advice,
    Audit,
    Delivery,
    Grant,
    Notice,
    PullLifecycle,
    Receipt,
    Repository,
)
from hosting.publication import Busy, Publication, locked

from .base import git
from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_reviews import ReviewCase, key

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/fixtures/advice.json").read_bytes()
)
ROUTES = sorted([*EXAMPLES["providers"], *EXAMPLES["handoff"]])


@override_settings(REVIEW_ROUTES=ROUTES)
class AdviceTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.create()
        self.policy = self.url + "/advice-policy"
        self.history = self.detail + "/advice"
        self.preview = self.history + "-preview"
        self.pins = dict(
            route="openai-api", model="example-model", generation="1", version="1", **self.tips
        )
        self.share = dict(
            **self.pins, actor="alex", visibility_version="0", body="Approved.\n", request_id=key()
        )

    def enable(self):
        response = self.post(self.owner, self.policy, **EXAMPLES["set"])
        self.assertEqual(response.json(), {"ok": True})

    def test_preview_and_member_share(self):
        self.assertEqual(
            self.member.get(self.policy).json(), dict(version=0, enabled=[], available=ROUTES)
        )
        self.enable()
        expected = dict(
            EXAMPLES["preview"],
            repo_id=self.repo["id"],
            number=1,
            generation=1,
            visibility_version=0,
            **self.tips,
            files=[dict(path="notes.txt", patch=self.patch().json()["text"])],
            omitted=[],
        )
        self.assertEqual(self.member.get(self.preview, self.pins).json(), expected)
        saved = self.post(self.member, self.history, **self.share).json()
        (entry,) = self.owner.get(self.history).json()["items"]
        self.assertEqual(
            entry,
            dict(
                EXAMPLES["advice"]["items"][0],
                id=saved["id"],
                created_at=entry["created_at"],
                generation=1,
                body=self.share["body"],
                **self.tips,
            ),
        )
        self.assertTrue(entry["created_at"].endswith("Z"))

    def test_operator_startup_and_saved_choices(self):
        for routes in ("openai-api,openai-api", "google-api, openai-codex", "unknown", ","):
            result = subprocess.run(
                [sys.executable, "manage.py", "check"],
                env=dict(
                    os.environ, GIT_PLATFORM_DATA=str(self.root), GIT_PLATFORM_REVIEW_ROUTES=routes
                ),
                capture_output=True,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Invalid GIT_PLATFORM_REVIEW_ROUTES", result.stderr)
        with self.settings(REVIEW_ROUTES=[]):
            self.assertEqual(self.member.get(self.policy).json(), EXAMPLES["disabled"])
            self.error(self.post(self.owner, self.policy, **EXAMPLES["set"]), 409, "policy_changed")
        self.enable()
        with self.settings(REVIEW_ROUTES=["google-api"]):
            self.enable()
            self.assertEqual(self.member.get(self.policy).json(), EXAMPLES["unavailable"])
            self.error(self.member.get(self.preview, self.pins), 403, "advice_disabled")
            for version in ("0", "1"):
                self.error(
                    self.post(
                        self.owner,
                        self.policy,
                        request_id=key(),
                        version=version,
                        routes="openai-api",
                    ),
                    409,
                    "policy_changed",
                )
            self.assertEqual(
                self.post(self.owner, self.policy, request_id=key(), version="1", routes="").json(),
                EXAMPLES["ack"],
            )
        self.assertEqual(
            self.owner.get(self.policy).json(), dict(version=2, enabled=[], available=ROUTES)
        )

    def test_route_set_validation_and_noop_audit(self):
        for routes in ("unknown", "openai-api,openai-api", " google-api", "google-api,"):
            self.error(
                self.post(self.owner, self.policy, request_id=key(), version="0", routes=routes),
                400,
                "invalid_input",
            )
        for version in ("", "-1", "01", "1" * 19, 1):
            self.error(
                self.post(self.owner, self.policy, request_id=key(), version=version, routes=""),
                400,
                "invalid_input",
            )
        for version, routes in (("0", []), ("0", reversed(ROUTES)), ("1", ROUTES)):
            response = self.post(
                self.owner, self.policy, version=version, routes=",".join(routes), request_id=key()
            )
            self.assertEqual(response.json(), EXAMPLES["ack"])
        self.assertEqual(
            self.owner.get(self.policy).json(), dict(version=1, enabled=ROUTES, available=ROUTES)
        )
        self.assertEqual(
            list(
                Audit.objects.filter(action="Update advice policy").values_list(
                    "subject", flat=True
                )
            ),
            ["1"],
        )
        for route in ROUTES:
            result = self.member.get(self.preview, dict(self.pins, route=route)).json()
            self.assertEqual(result["route"], route)
            self.assertEqual(result["instruction"], EXAMPLES["preview"]["instruction"])

    def test_denial_before_target_lookup_and_scoped_ceilings(self):
        self.enable()

        def token(scope):
            return bearer(self.post(sign_in(), TOKENS, **issuance(scope)).json()["token"])

        reader, writer = token("read"), token("write")
        self.assertEqual(reader.get(self.policy).status_code, 200)
        self.assertEqual(reader.get(self.history).json(), dict(items=[], next=None))
        self.error(reader.get(self.preview, self.pins), 403, "forbidden")
        self.error(self.post(reader, self.history, **self.share), 403, "forbidden")
        self.assertEqual(writer.get(self.preview, self.pins).json()["actor"], "lab")
        for client in (reader, writer, self.member):
            self.error(self.post(client, self.policy, **EXAMPLES["set"]), 403, "forbidden")
        other = self.post(self.owner, "/api/v1/repos", name="other").json()
        self.error(
            writer.get(f"/api/v1/repos/{other['id']}/advice-policy"), 404, "repository_not_found"
        )
        self.assertEqual(self.post(self.member, self.history, **self.share).status_code, 200)
        Grant.objects.all().delete()
        for visibility, status, code in (
            ("private", 404, "repository_not_found"),
            ("public", 403, "forbidden"),
        ):
            Repository.objects.update(visibility=visibility)
            for path in (self.policy, self.history, self.preview, self.pulls + "/2/advice"):
                self.error(self.member.get(path), status, code)
                self.error(self.client.get(path), 401, "auth_required")
            self.error(self.post(self.member, self.history, **self.share), status, code)

    def test_invalid_envelopes_and_pins(self):
        self.enable()
        for changes in (
            dict(model="a/b"),
            dict(model="_"),
            dict(model="é"),
            dict(model="A" * 101),
            dict(route="api"),
            dict(head_oid="A" * 40),
            dict(base_oid="a" * 39),
            dict(generation="0"),
            dict(version="00"),
            dict(instruction="override"),
        ):
            self.error(
                self.member.get(self.preview, dict(self.pins, **changes)), 400, "invalid_input"
            )
        self.error(
            self.member.get(self.preview + "?" + urlencode(self.pins) + "&route=openai-api"),
            400,
            "invalid_input",
        )
        for changes in (
            dict(request_id=key().replace("-", "")),
            dict(visibility_version="01"),
            dict(body=" \n\u2001"),
            dict(body="a" * 16001),
            dict(body="a\0"),
            dict(body=None),
        ):
            self.error(
                self.post(self.member, self.history, **dict(self.share, **changes)),
                400,
                "invalid_input",
            )
        self.error(
            self.post(self.member, self.history + "?foo=1", **self.share), 400, "invalid_input"
        )
        duplicate = json.dumps(self.share)[:-1] + ',"actor":"alex"}'
        self.error(
            self.member.post(self.history, data=duplicate, content_type="application/json"),
            400,
            "invalid_input",
        )
        self.error(self.member.get(self.pulls + "/9/advice-preview", self.pins), 404, "not_found")
        self.assertFalse(Advice.objects.exists())

    def test_historical_share_replay_without_git_or_review_effects(self):
        self.enable()

        def effects():
            return (
                self.owner.get(self.detail + "/review").json(),
                git(self.bare, "show-ref"),
                [model.objects.count() for model in (Audit, Notice, Activity, Delivery)],
            )

        before = effects()
        saved = self.post(self.member, self.history, **self.share).json()
        self.assertEqual(effects(), before)
        self.error(self.post(self.owner, self.history, **self.share), 409, "actor_changed")
        self.error(
            self.post(self.member, self.history, **dict(self.share, actor="lab")),
            409,
            "actor_changed",
        )
        self.error(
            self.post(self.member, self.history, **dict(self.share, model="!")),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.member, self.pulls + "/2/advice", **self.share),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.owner, self.policy, **dict(EXAMPLES["set"], routes="unknown")),
            409,
            "request_id_conflict",
        )
        fresh = dict(self.share, request_id=key())
        for state in ("closed", "open"):
            self.assertEqual(
                self.post(
                    self.owner,
                    self.detail + "/state",
                    state=state,
                    generation="1",
                    request_id=key(),
                ).status_code,
                200,
            )
            self.error(self.member.get(self.preview, self.pins), 409, "revision_changed")
            self.error(self.post(self.member, self.history, **fresh), 409, "revision_changed")
        git(self.bare, "update-ref", "-d", "refs/heads/fix/http")
        self.error(
            self.member.get(self.preview, dict(self.pins, generation="2")),
            409,
            "comparison_unavailable",
        )
        with (
            self.settings(REVIEW_ROUTES=[]),
            patch.object(Publication, "run", side_effect=AssertionError),
        ):
            self.assertEqual(self.post(self.member, self.history, **self.share).json(), saved)
            self.assertEqual(self.member.get(self.history).json()["items"][0]["id"], saved["id"])

    def test_authorized_replay_during_a_push(self):
        self.enable()
        saved = self.post(self.member, self.history, **self.share).json()
        repo = Repository.objects.get(pk=self.repo["id"])
        with locked(repo), patch("hosting.publication.LOCK_TIMEOUT", 0):
            self.assertEqual(self.post(self.member, self.history, **self.share).json(), saved)
            fresh = dict(self.share, request_id=key())
            self.error(self.post(self.member, self.history, **fresh), 503, "service_unavailable")
            self.error(self.post(self.owner, self.history, **self.share), 409, "actor_changed")
            Grant.objects.all().delete()
            self.error(
                self.post(self.member, self.history, **self.share), 404, "repository_not_found"
            )
        self.assertEqual(Advice.objects.count(), 1)

    def test_error_order_and_moved_tips(self):
        self.enable()
        self.file.write_text("moved")
        self.push()
        self.error(self.member.get(self.preview, self.pins), 409, "revision_changed")
        for changes, status, code in (
            (dict(visibility_version="1", route="google-api", version="0"), 409, "policy_changed"),
            (dict(visibility_version="1", route="google-api"), 403, "advice_disabled"),
            (dict(visibility_version="1"), 409, "visibility_changed"),
            ({}, 409, "revision_changed"),
        ):
            self.error(
                self.post(self.member, self.history, **dict(self.share, **changes)), status, code
            )
        self.assertFalse(Advice.objects.exists())

    def test_recheck_sql_even_on_git_failure(self):
        self.enable()

        def change_visibility(*args):
            for value in ("public", "private"):
                Repository.objects.update(visibility=value)
            return None

        with patch.object(Publication, "comparison", change_visibility):
            self.error(self.member.get(self.preview, self.pins), 503, "service_unavailable")
            self.share["visibility_version"] = "2"
            self.error(
                self.post(self.member, self.history, **self.share), 409, "visibility_changed"
            )

        def close(*args):
            PullLifecycle.objects.update(state="closed")
            raise GitTimeout()

        with patch.object(Publication, "comparison", close):
            self.error(self.member.get(self.preview, self.pins), 409, "revision_changed")
        self.assertFalse(Advice.objects.exists())

    def test_git_holds_writer_lock_and_failed_read_rechecks_policy(self):
        self.enable()

        def disable(work, pull):
            with self.assertRaises(Busy), locked(work.repo, deadline=0):
                self.fail("The writer lock was released before reading Git.")
            result = self.post(self.owner, self.policy, routes="", version="1", request_id=key())
            self.assertEqual(result.json(), EXAMPLES["ack"])
            raise GitTimeout()

        with patch.object(Publication, "comparison", disable):
            self.error(self.post(self.member, self.history, **self.share), 409, "policy_changed")
        self.assertFalse(Advice.objects.exists())
        self.assertFalse(Receipt.objects.filter(endpoint=self.history).exists())

    def test_revocation_during_success_and_failure(self):
        self.enable()
        compare = Publication.comparison
        for share in (False, True):
            for fail in (True, False):

                def revoke(work, pull, fail=fail):
                    result = compare(work, pull)
                    Grant.objects.all().delete()
                    if fail:
                        raise GitTimeout()
                    return result

                with transaction.atomic(), patch.object(Publication, "comparison", revoke):
                    response = (
                        self.post(self.member, self.history, **self.share)
                        if share
                        else self.member.get(self.preview, self.pins)
                    )
                    self.error(response, 404, "repository_not_found")
                    transaction.set_rollback(True)
        self.assertFalse(Advice.objects.exists())

    def test_patch_kinds_literal_paths_and_cutoff_in_git_order(self):
        self.enable()
        for name, data in {
            "01*": b"literal",
            "01other": b"only here",
            "02": b"\0",
            "03": b"\xff",
            "04": b"x" * (512 * 1024),
            "05": b'"' * 35000,
            "07\nø": b"still included",
        }.items():
            (self.work / name).write_bytes(data)
        (self.work / "06").symlink_to("01other")
        for n in range(8, 22):
            (self.work / str(n).zfill(2)).touch()
        self.pins["head_oid"] = self.push()
        response = self.member.get(self.preview, self.pins).json()
        self.assertEqual(
            response["omitted"],
            [
                dict(path=path, reason=reason)
                for path, reason in (
                    ("02", "binary"),
                    ("03", "unsupported"),
                    ("04", "too_large"),
                    ("05", "budget"),
                    ("06", "unsupported"),
                    ("20", "file_limit"),
                    ("21", "file_limit"),
                    ("notes.txt", "file_limit"),
                )
            ],
        )
        self.assertEqual(
            [f["path"] for f in response["files"]],
            ["01*", "01other", "07\nø", *[str(n).zfill(2) for n in range(8, 20)]],
        )
        self.assertNotIn("only here", response["files"][0]["patch"])

    def test_utf8_budget_includes_array_punctuation_and_skips_whole_patches(self):
        self.enable()
        path = self.work / "Ω"
        path.write_text("ø")

        def preview():
            self.pins["head_oid"] = self.push()
            return self.member.get(self.preview, self.pins).json()["files"]

        def size(files):
            return len(
                json.dumps(
                    files, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                ).encode()
            )

        initial = preview()
        self.assertEqual(len(initial), 2)
        path.write_text("ø" + "a" * (65536 - size(initial)))
        self.assertEqual(size(preview()), 65536)
        path.write_text(path.read_text() + "a")
        self.assertEqual(preview(), initial[:1])

    def test_empty_selection_deadline_and_limits(self):
        self.enable()
        self.file.write_bytes(b"\x00")
        self.pins["head_oid"] = self.push()
        self.assertEqual(self.member.get(self.preview, self.pins).json()["files"], [])
        manual = dict(self.share, **self.pins)
        self.assertEqual(self.post(self.member, self.history, **manual).status_code, 200)
        with patch("hosting.publication.READ_TIMEOUT", 0):
            self.error(self.member.get(self.preview, self.pins), 503, "service_unavailable")
        with patch("hosting.advice.RESPONSE_BYTES", 100):
            self.error(self.member.get(self.preview, self.pins), 413, "limit_exceeded")
        path = self.work / os.fsdecode(b"bad-\xff")
        path.touch()
        self.pins["head_oid"] = self.push()
        self.error(self.member.get(self.preview, self.pins), 400, "invalid_input")
        for i in range(500):
            (self.work / str(i)).touch()
        self.pins["head_oid"] = self.push()
        self.error(self.member.get(self.preview, self.pins), 413, "limit_exceeded")

    def test_cursor_and_long_unicode_bodies(self):
        self.enable()
        for _ in range(26):
            response = self.post(
                self.member, self.history, **dict(self.share, request_id=key(), body="🦉" * 16000)
            )
            self.assertEqual(response.status_code, 200, response.content)
        page = self.member.get(self.history)
        self.assertLess(len(page.content), 8 * 1024**2)
        self.assertEqual([row["id"] for row in page.json()["items"]], list(range(26, 1, -1)))
        self.assertEqual(page.json()["next"], 2)
        last = self.member.get(self.history, {"before": "2"}).json()
        self.assertIsNone(last["next"])
        self.assertEqual([row["id"] for row in last["items"]], [1])
        self.error(self.member.get(self.history, {"before": "00"}), 400, "invalid_input")

    def blocked(self, sql, values=()):
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, values)

    def test_sql_policy_and_pin_constraints(self):
        self.enable()
        for routes in (
            ["other"],
            ["openai-api"] * 2,
            ["openai-api"],
            ["openai-api", "google-api"],
            "google-api",
        ):
            self.blocked(
                "UPDATE hosting_advicepolicy SET routes=%s,version=2", [json.dumps(routes)]
            )
        self.blocked("UPDATE hosting_advicepolicy SET routes='[]', version=3")
        self.blocked("DELETE FROM hosting_advicepolicy")
        self.blocked(
            "INSERT OR REPLACE INTO hosting_advicepolicy SELECT * FROM hosting_advicepolicy"
        )
        saved = self.post(self.member, self.history, **self.share)
        self.assertEqual(saved.status_code, 200)
        first = Advice.objects.values().get()
        for name, value in (
            ("base_oid", "a" * 39),
            ("head_oid", "A" * 40),
            ("generation", 0),
            ("generation", 2),
            ("model", "-x"),
            ("model", "a/b"),
            ("model", "a" * 101),
            ("model", "a\0b"),
            ("route", "unknown"),
            ("route", "google-api"),
            ("body", "x" * 16001),
            ("body", " \t\n\u00a0\u3000"),
        ):
            with (
                self.subTest(name=name, value=str(value)[:12]),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Advice.objects.create(**{**first, "id": None, "request_id": key(), name: value})
        Advice.objects.create(**dict(first, id=None, request_id=key(), model="A._-19"))
        self.assertEqual(Advice.objects.count(), 2)

    def test_sql_immutable_advice_and_receipts_on_both_keys(self):
        self.enable()
        self.assertEqual(self.post(self.member, self.history, **self.share).status_code, 200)
        for table in ("advice", "receipt"):
            rows = f"hosting_{table}"
            self.blocked(f"UPDATE {rows} SET author_id=1 WHERE author_id=2")
            self.blocked(f"DELETE FROM {rows} WHERE author_id=2")
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT * FROM {rows} WHERE author_id=2")
                names = [field[0] for field in cursor.description]
                values = dict(zip(names, cursor.fetchone(), strict=True))
            for changes in (dict(id=999), dict(request_id=key().replace("-", ""))):
                self.blocked(
                    f"INSERT OR REPLACE INTO {rows} ({','.join(names)}) VALUES ({','.join(['%s'] * len(names))})",
                    list(dict(values, **changes).values()),
                )
        self.assertEqual(Receipt.objects.filter(endpoint=self.history).count(), 1)
