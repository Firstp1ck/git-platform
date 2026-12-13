import base64
import hashlib
import io
import json
import secrets
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings

from hosting import destinations, receiver
from hosting.models import EVENTS, Delivery, Repository, Subscription

from .test_integrations import EXAMPLES, IntegrationCase
from .test_reviews import key

MANIFEST = json.loads(
    (Path(__file__).resolve().parents[3] / "wiki/fixtures/extensions.json").read_text()
)


class ExtensionTests(IntegrationCase):
    def setUp(self):
        super().setUp()
        self.catalog = self.integration + "/extensions"
        self.service = dict(self.target, manifest=MANIFEST)
        self.configure(self.service)

    def test_owner_catalog_and_legacy_writes(self):
        Repository.objects.create(owner=self.sponsor, name="other")
        self.error(self.member.get(self.catalog), 403, "forbidden")
        self.error(self.owner.get(self.catalog, {"extra": "1"}), 400, "invalid_input")
        plain = dict(self.target, name="other", key=secrets.token_hex(32))
        self.configure(self.service, plain)
        hooks = self.owner.get(self.hooks).json()
        first, second = hooks["destinations"]
        self.assertEqual(hooks.keys(), EXAMPLES["hooks"].keys())
        self.assertEqual(first.keys(), EXAMPLES["hooks"]["destinations"][0].keys())
        approval = self.confirmation("release.published")
        self.error(self.post(self.member, self.hooks, **approval), 403, "forbidden")
        refused = self.post(self.owner, self.hooks, **dict(approval, events="issue.opened"))
        self.error(refused, 400, "invalid_input")
        self.assertIn("release.published", refused.json()["detail"])
        self.assertFalse(Subscription.objects.exists())
        hook = self.write(self.hooks, **approval)["id"]
        self.assertEqual(
            self.owner.get(self.hooks).json()["items"][0].keys(),
            EXAMPLES["hooks"]["items"][0].keys(),
        )
        self.assertEqual(
            self.owner.get(self.catalog).json(),
            dict(
                configuration="ready",
                destinations=[
                    dict(name="builds", revision=first["revision"], manifest=MANIFEST),
                    dict(name="other", revision=second["revision"], manifest=None),
                ],
                subscriptions=[dict(id=hook, name="builds", revision=first["revision"])],
            ),
        )
        self.write(f"{self.hooks}/{hook}/remove")
        self.assertEqual(self.owner.get(self.catalog).json()["subscriptions"], [])

    def test_check_candidate_and_pause_whole_file(self):
        candidate = self.config.with_name("candidate.json")
        candidate.touch(mode=0o600)
        candidate.write_bytes(self.config.read_bytes())
        self.configure(self.target)
        output = io.StringIO()
        with patch.object(receiver, "send") as send:
            call_command("check_extensions", str(candidate), stdout=output)
            send.assert_not_called()
        (row,) = json.loads(output.getvalue())
        self.assertEqual(row, dict(destinations.parse(self.service).approval, manifest=MANIFEST))
        self.assertNotEqual(self.confirmation()["revision"], row["revision"])
        candidate.chmod(0o644)
        with self.assertRaises(CommandError):
            call_command("check_extensions", str(candidate))
        self.subscribe()
        self.open_issue()
        other = dict(self.target, name="bad", key=secrets.token_hex(32))
        for bad in (
            None,
            [],
            {},
            dict(MANIFEST, extra=True),
            dict(MANIFEST, manifestVersion=True),
            dict(MANIFEST, manifestVersion=2),
            dict(MANIFEST, title="   "),
            dict(MANIFEST, title="a" * 81),
            dict(MANIFEST, description="a" * 501),
            dict(MANIFEST, version="a" * 33),
            dict(MANIFEST, description="two\nlines"),
            dict(MANIFEST, version="\u202e"),
            dict(MANIFEST, allowedEvents=[]),
            dict(MANIFEST, allowedEvents=[{}]),
            dict(MANIFEST, allowedEvents=["unknown"]),
            dict(MANIFEST, allowedEvents=["issue.opened"] * 2),
            *(
                dict(MANIFEST, helpPath=path)
                for path in (
                    "/events",
                    "https://other.invalid/",
                    "//other.invalid",
                    "/../help",
                    "/%2f",
                    "/a?b",
                    "/a#b",
                    "/a\\b",
                    "/a//b",
                    "/" + "a" * 256,
                    None,
                )
            ),
        ):
            with self.subTest(manifest=bad):
                self.configure(self.target, dict(other, manifest=bad))
                self.assertEqual(destinations.configuration(), ("invalid", {}))
        with self.assertRaises(CommandError):
            call_command("check_extensions")
        with patch.object(receiver, "send") as send, self.assertRaises(CommandError):
            self.operate("deliver_events")
        send.assert_not_called()
        self.assertEqual(Delivery.objects.get().attempt_count, 0)
        self.assertEqual(self.owner.get(self.catalog).json()["destinations"], [])

    def test_revision_precedence_replay_and_changed_scope(self):
        expanded = dict(MANIFEST, allowedEvents=["issue.opened", "release.published"])
        self.configure(dict(self.target, manifest=expanded))
        approval = self.confirmation()
        self.configure(self.service)
        self.error(
            self.post(self.owner, self.hooks, **dict(approval, visibility_version="1")),
            409,
            "visibility_changed",
        )
        self.error(self.post(self.owner, self.hooks, **approval), 409, "destination_changed")
        self.configure(dict(self.target, manifest=expanded))
        result = self.write(self.hooks, **approval)
        self.open_issue()
        self.configure(dict(self.target, manifest=dict(expanded, description="New purpose")))
        self.assertFalse(self.owner.get(self.hooks).json()["items"][0]["active"])
        catalog = self.owner.get(self.catalog).json()
        self.assertEqual(catalog["subscriptions"][0]["revision"], approval["revision"])
        self.assertNotEqual(catalog["destinations"][0]["revision"], approval["revision"])
        self.assertEqual(self.write(self.hooks, **approval), result)
        with patch.object(receiver, "send") as send:
            self.operate("deliver_events")
            send.assert_not_called()
        self.assertEqual(Delivery.objects.get().status, "stopped")
        self.write(f"{self.hooks}/{result['id']}/remove")

    def test_manifest_rollback_with_a_fresh_generation_keeps_old_work_inactive(self):
        broad = dict(MANIFEST, allowedEvents=["issue.opened", "release.published"])
        self.configure(dict(self.target, generation=7, manifest=broad))
        self.subscribe()
        self.open_issue()
        self.configure(dict(self.service, generation=8))
        self.assertFalse(self.owner.get(self.hooks).json()["items"][0]["active"])
        self.configure(dict(self.target, generation=9, manifest=broad))
        self.assertFalse(self.owner.get(self.hooks).json()["items"][0]["active"])
        with patch.object(receiver, "send") as send:
            self.operate("deliver_events")
            send.assert_not_called()
        self.assertEqual(Delivery.objects.get().status, "stopped")

    def test_retry_and_worker_recheck_permissions_even_with_matching_binding(self):
        self.configure(dict(self.target, manifest=dict(MANIFEST, allowedEvents=["issue.opened"])))
        self.subscribe()
        self.open_issue()
        with patch.object(receiver, "send", return_value=503):
            self.operate("deliver_events")
        row = Delivery.objects.get()
        self.configure(self.service)
        self.error(
            self.post(
                self.owner, f"{self.deliveries}/{row.pk}/retry", request_id=key(), attempt="1"
            ),
            409,
            "destination_changed",
        )
        target = destinations.parse(self.service)
        # Isolate the permission check from revision equality.
        target = replace(target, revision=row.hook.revision)
        with patch.object(
            destinations, "configuration", return_value=("ready", {"builds": target})
        ):
            self.error(
                self.post(
                    self.owner, f"{self.deliveries}/{row.pk}/retry", request_id=key(), attempt="1"
                ),
                409,
                "destination_changed",
            )
            self.open_issue()
            with patch.object(receiver, "send") as send:
                self.operate("deliver_events")
                send.assert_not_called()
            self.assertEqual(Delivery.objects.last().status, "stopped")

    def test_restore_disarms_extensions_and_visibility_revokes_approval(self):
        self.configure(dict(self.target, manifest=dict(MANIFEST, allowedEvents=["issue.opened"])))
        hook = self.subscribe()
        self.open_issue()
        self.change_visibility("public")
        self.assertEqual(Delivery.objects.get().status, "stopped")
        self.write(f"{self.hooks}/{hook}/remove")
        self.subscribe()
        self.open_issue()
        with patch.object(receiver, "send") as send:
            call_command("disarm_deliveries", stdout=io.StringIO())
            self.operate("deliver_events")
            send.assert_not_called()
        self.assertEqual(Delivery.objects.filter(status="stopped").count(), 2)
        self.assertEqual(self.owner.get(self.catalog).json()["subscriptions"], [])

    @override_settings(HYBRID_ENABLED=True)
    def test_private_space_activity_never_reaches_extensions(self):
        def change(action, **values):
            response = self.post(
                self.owner,
                self.url + "/space-preview",
                action=action,
                space="",
                input=json.dumps(values),
            )
            self.assertEqual(response.status_code, 200, response.content)
            preview = response.json()
            return self.write(
                self.url + "/space-confirm", plan=preview["plan"], sha256=preview["sha256"]
            )["space"]

        change("mode", mode="hybrid", name="lab/relay", seal="")
        self.configure(dict(self.target, manifest=dict(MANIFEST, allowedEvents=list(EVENTS))))
        self.subscribe(",".join(EVENTS))
        space = self.url + "/spaces/" + change("create", name="Internal", base="")
        upload = dict(
            version=str(self.owner.get(space).json()["version"]),
            filename="draft",
            size="3",
            sha256=hashlib.sha256(b"abc").hexdigest(),
            request_id=key(),
        )
        response = self.owner.post(
            space + "/files",
            b"abc",
            content_type="application/octet-stream",
            HTTP_X_UPLOAD_METADATA=base64.urlsafe_b64encode(json.dumps(upload).encode())
            .decode()
            .rstrip("="),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(Delivery.objects.exists())
        self.open_issue()
        self.assertEqual(Delivery.objects.get().event, "issue.opened")

    def test_inactive_owner_stops_extension_work(self):
        self.configure(dict(self.target, manifest=dict(MANIFEST, allowedEvents=["issue.opened"])))
        self.subscribe()
        self.open_issue()
        owner = self.repo_row.owner
        owner.is_active = False
        owner.save(update_fields=["is_active"])
        with patch.object(receiver, "send") as send:
            self.operate("deliver_events")
            send.assert_not_called()
        self.assertEqual(Delivery.objects.get().status, "stopped")
