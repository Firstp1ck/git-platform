import io
import json
import os
import socket
import ssl
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from hosting import merges
from hosting.errors import Limit, Problem
from hosting.management.locks import exclusive
from hosting.mirrors import connections, objects, refs, transport, worker
from hosting.models import (
    LatestChange,
    MergePolicy,
    Mirror,
    MirrorAttempt,
    PendingReceive,
    Receipt,
    Repository,
    RepositoryMode,
)
from hosting.publication import locked

from .base import BackendCase, client_for, git
from .test_accounts import TOKENS, bearer, issuance, sign_in

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = json.loads((ROOT / "docs/fixtures/mirrors.json").read_text())
with patch.object(sys, "path", [str(ROOT / "tests"), *sys.path]):
    import mirror_peer

CONNECT = socket.socket.connect


def key():
    return str(uuid4())


class Interrupted(BaseException):
    pass


@override_settings(HYBRID_ENABLED=True)
class MirrorCase(BackendCase):
    def setUp(self):
        super().setUp()
        self.rid = self.repo["id"]
        self.path = self.url + "/mirrors"
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.folder / "operator.json"
        self.config.touch(mode=0o600)
        self.vault = self.folder / "vault"
        self.vault.mkdir(mode=0o700)
        self.target = dict(
            name="archive",
            direction="push",
            repo_id=self.rid,
            generation=1,
            host=mirror_peer.HOST,
            path=mirror_peer.PATH,
            port=443,
            address=mirror_peer.ADDRESS,
            username="example",
            token="synthetic-test-token",
        )
        self.configure()
        self.enterContext(
            patch.dict(
                os.environ,
                GIT_PLATFORM_MIRRORS=str(self.config),
                GIT_PLATFORM_MIRROR_VAULT=str(self.vault),
            )
        )
        self.enterContext(
            patch.object(
                socket.socket, "connect", side_effect=AssertionError("Unexpected connection")
            )
        )
        self.enterContext(
            patch.object(transport, "lookup", side_effect=AssertionError("Unexpected DNS lookup"))
        )

    def configure(self, **values):
        self.target.update(values)
        self.config.write_text(json.dumps({"remotes": [self.target]}))

    def listing(self):
        response = self.owner.get(self.path)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def item(self):
        (item,) = self.listing()["items"]
        return item

    def payload(self, **values):
        listing = self.listing()
        data = dict(
            EXAMPLES["custom"],
            request_id=key(),
            repository="lab/relay",
            mode=listing["mode"],
            mode_version=str(listing["mode_version"]),
            visibility_version=str(listing["visibility_version"]),
        )
        if values.pop("operator", False):
            (target,) = listing["remotes"]
            data.update(
                remote=target["name"],
                direction=target["direction"],
                url=target["url"],
                revision=target["revision"],
            )
        data.update(values)
        return data

    def add(self, **values):
        result = self.post(self.owner, self.path, **self.payload(**values))
        self.assertEqual(result.status_code, 200, result.content)
        return result.json()["id"]

    def control(self, action, **values):
        item = self.item()
        data = dict(request_id=key(), version=str(item["version"]))
        if action == "approve":
            data.update(
                digest=item["digest"], confirm="exact" if item["policy"] == "exact" else "sync"
            )
        data.update(values)
        result = self.post(self.owner, f"{self.path}/{item['id']}/{action}", **data)
        self.assertEqual(result.json(), {"ok": True}, result.content)
        return data

    def tick(self, result=None):
        output = io.StringIO()
        call_command("sync_mirrors", self.rid, stdout=output)
        self.assertNotIn(self.target["token"], output.getvalue())
        self.assertNotIn(mirror_peer.HOST, output.getvalue())
        row = self.item()
        if result:
            self.assertEqual(row["result"], result, row)
        return row

    def mode(self, mode):
        preview = self.post(
            self.owner,
            self.url + "/space-preview",
            action="mode",
            space="",
            input=json.dumps(dict(name="lab/relay", mode=mode, seal="")),
        )
        self.assertEqual(preview.status_code, 200, preview.content)
        result = self.post(
            self.owner,
            self.url + "/space-confirm",
            plan=preview.json()["plan"],
            sha256=preview.json()["sha256"],
            request_id=key(),
        )
        self.assertEqual(result.status_code, 200, result.content)


class ControlTests(MirrorCase):
    def test_scoped_owner_and_session_csrf(self):
        browser = sign_in()
        for scope in ("read", "write"):
            token = self.post(browser, TOKENS, **issuance(scope)).json()["token"]
            scoped = bearer(token)
            self.error(scoped.get(self.path), 403, "forbidden")
            self.error(self.post(scoped, self.path, **self.payload()), 403, "forbidden")
        self.assertEqual(browser.get(self.path).json(), self.listing())
        del browser.defaults["HTTP_X_CSRFTOKEN"]
        self.error(self.post(browser, self.path, **self.payload()), 403, "csrf_failed")

    def test_listing_limit_and_projected_destination_size(self):
        self.add()
        link = Mirror.objects.get()
        tips = {f"refs/heads/b{k}": "1" * 40 for k in range(1000)}
        with self.assertRaises(Limit):
            refs.plan(link, {"refs/heads/main": "2" * 40}, tips, None, None, set())
        header = transport.packet(b"# service=git-upload-pack\n") + b"0000"
        rows = b"".join(transport.packet(f"{oid} {ref}\n".encode()) for ref, oid in tips.items())
        listing = transport.parse(header + rows + b"0000", transport.UPLOAD)
        self.assertEqual(listing.tips, tips)
        extra = transport.packet(("2" * 40 + " refs/heads/main\n").encode())
        with self.assertRaises(Limit):
            transport.parse(header + rows + extra + b"0000", transport.UPLOAD)
        for bad in (
            header + rows,
            header + rows + b"0000" + extra,
            header + b"0000" + transport.packet(b"\n"),
        ):
            with self.assertRaises(refs.Stop):
                transport.parse(bad, transport.UPLOAD)

    def test_owner_scope_receipt_rotation_and_cleanup(self):
        self.error(Client().get(self.path), 401, "auth_required")
        self.error(self.member.get(self.path), 404, "repository_not_found")
        data = self.payload(username="demo", token="synthetic-credential")
        response = self.post(self.owner, self.path, **data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(data["token"], str(self.listing()))
        self.assertNotIn(data["token"], str(list(Receipt.objects.values())))
        (secret,) = self.vault.iterdir()
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.error(
            self.post(self.owner, self.path, **dict(data, token="different")),
            409,
            "request_id_conflict",
        )
        self.control("pause")
        reconnect = self.control(
            "reconnect",
            url=data["url"],
            revision="",
            username="demo",
            token="new-token",
            confirm="preview",
        )
        self.assertFalse(secret.exists())
        self.assertEqual(self.post(self.owner, self.path, **data).json(), response.json())
        (secret,) = self.vault.iterdir()
        self.assertIn("new-token", secret.read_text())
        secret.chmod(0o644)
        self.assertFalse(self.item()["available"])
        self.control("remove")
        self.assertFalse(list(self.vault.iterdir()))
        self.assertEqual(
            self.post(self.owner, self.path + "/1/reconnect", **reconnect).json(), {"ok": True}
        )
        self.assertFalse(list(self.vault.iterdir()))
        self.assertEqual(self.listing()["items"], [])

    def test_invalid_paths_and_operator_fail_closed(self):
        for direction in ("pull", "push"):
            for suffix in ("", ".git"):
                path = "/prefix/git/spaces/123/" + "a" * 32 + suffix
                self.configure(path=path, direction=direction)
                self.assertEqual(self.listing()["configuration"], "invalid")
                data = self.payload(direction=direction, url="https://git.example.org" + path)
                self.error(self.post(self.owner, self.path, **data), 400, "invalid_input")
        for url in (
            "http://example.org/a",
            "https://example.org:443/a",
            "https://127.0.0.1/a",
            "https://host/r",
            "https://Example.org/a",
            "https://example.org/../r",
            "https://example.org/a?b",
        ):
            self.error(
                self.post(self.owner, self.path, **self.payload(url=url)), 400, "invalid_input"
            )
        self.add()
        self.assertTrue(self.item()["available"])
        self.control("pause")
        self.error(
            self.post(
                self.owner,
                self.path + "/1/reconnect",
                **dict(EXAMPLES["reconnect"], url=data["url"], version="2"),
            ),
            400,
            "invalid_input",
        )

    def test_rollback_duplicate_and_limits(self):
        self.add(direction="push")
        duplicate = self.payload(direction="push", username="test", token="sensitive")
        duplicate["url"] = duplicate["url"].removesuffix(".git")
        self.error(self.post(self.owner, self.path, **duplicate), 409, "mirror_exists")
        self.assertFalse(list(self.vault.iterdir()))
        self.error(self.post(self.owner, self.path, **self.payload()), 409, "mirror_unavailable")
        for name in ("-bad", "a,,b", "a,a", "x..y", "a?b", "a.lock", "bad\\path", "a*", "bad name"):
            self.error(
                self.post(self.owner, self.path, **self.payload(branches=name)),
                400,
                "invalid_input",
            )
        self.error(
            self.post(self.owner, self.path, **self.payload(branches="é" * 128)),
            413,
            "limit_exceeded",
        )
        for i in range(7):
            self.add(direction="push", url=f"https://git.example.org/repo{i}")
        self.error(
            self.post(
                self.owner,
                self.path,
                **self.payload(direction="push", url="https://git.example.org/full"),
            ),
            413,
            "limit_exceeded",
        )

    def test_mode_round_trip_and_owner_loss(self):
        self.mode("public")
        self.add(direction="push")
        self.mode("hybrid")
        self.assertFalse(self.item()["available"])
        self.mode("public")
        self.assertFalse(self.item()["available"])
        self.tick("unavailable")
        self.control("remove")
        self.add(direction="push")
        User.objects.filter(username="lab").update(is_active=False)
        call_command("sync_mirrors", self.rid, stdout=io.StringIO())
        self.assertEqual(Mirror.objects.last().result, "unavailable")

    def test_sql_guards_and_hybrid_exclusion(self):
        self.add()
        self.control("pause")
        preview = self.post(
            self.owner,
            self.url + "/space-preview",
            action="mode",
            space="",
            input=json.dumps(dict(name="lab/relay", mode="hybrid", seal="")),
        )
        self.error(preview, 409, "mirror_unavailable")
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepositoryMode.objects.update(mode="hybrid", version=2, store="a" * 32)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Mirror.objects.update(direction="push", version=3)
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("INSERT OR REPLACE INTO hosting_mirror SELECT * FROM hosting_mirror")
        self.control("remove")
        self.mode("hybrid")
        self.error(self.post(self.owner, self.path, **self.payload()), 409, "mirror_unavailable")

    def test_mixed_dns_answers_and_worker_lock(self):
        target = connections.Connection("https://git.example.org/test", "push", 1, "")
        for addresses in ([], ["1.1.1.1", "127.0.0.1"], ["::1"], ["1.1.1.1", "fc00::1"]):
            with (
                patch.object(transport, "lookup", return_value=addresses),
                self.assertRaises(refs.Stop),
            ):
                transport.pin(target, 0)
        with patch.object(transport, "lookup", return_value=["1.1.1.1", "2606:4700:4700::1111"]):
            self.assertEqual(transport.pin(target, 0), "1.1.1.1")
        with exclusive(self.rid, "mirror"), self.assertRaises(CommandError):
            call_command("sync_mirrors", self.rid)


class TransferTests(MirrorCase):
    def setUp(self):
        super().setUp()
        self.http, self.remote = self.enterContext(
            mirror_peer.peer(self.folder, {"PATH": os.defpath}, self.target["token"])
        )

        def local(sock, address):
            self.assertEqual(address, (mirror_peer.ADDRESS, 443))
            return CONNECT(sock, ("127.0.0.1", self.http.server_port))

        self.enterContext(patch.object(socket.socket, "connect", local))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(self.folder / "test.pem"))
        self.enterContext(patch.object(transport, "trust", return_value=context))
        self.work = self.folder / "work"
        git(self.folder, "init", "-b", "main", "work")
        self.first = self.commit("first")
        git(self.work, "branch", "release")
        git(self.work, "tag", "-a", "v1", "-m", "annotated")
        self.tag = git(self.work, "rev-parse", "v1")

    def commit(self, text):
        (self.work / "example.py").write_text(text)
        git(self.work, "add", ".")
        git(self.work, "commit", "-m", text)
        return git(self.work, "rev-parse", "HEAD")

    def incoming(self, **values):
        git(self.work, "push", str(self.remote), "main", "release", "refs/tags/v1")
        self.configure(direction="pull")
        self.add(operator=True, **values)
        self.tick("preview")
        self.control("approve")

    def test_real_push_exact_on_change_omits_unselected_and_deletes(self):
        git(self.work, "push", str(self.bare), "main", "release", "refs/tags/v1")
        hidden = self.commit("private")
        git(self.work, "push", str(self.bare), "HEAD:refs/heads/hidden")
        self.add(
            operator=True, branches="release,main", policy="exact", confirm="new", on_push="yes"
        )
        self.assertFalse(self.http.calls)
        self.assertEqual(self.tick("preview")["total"], 3)
        self.assertEqual(git(self.remote, "for-each-ref"), "")
        self.control("approve")
        self.tick("synced")
        self.assertEqual(git(self.remote, "rev-parse", "v1"), self.tag)
        self.assertNotIn(
            hidden,
            git(self.remote, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"),
        )
        count = len(self.http.calls)
        self.tick("synced")
        self.assertEqual(len(self.http.calls), count)
        git(self.work, "push", str(self.bare), "main", ":refs/heads/release")
        self.tick("synced")
        self.assertEqual(git(self.remote, "rev-parse", "main"), hidden)
        self.assertEqual(git(self.remote, "branch", "--list", "release"), "")
        self.control("remove")
        self.add(operator=True, branches="main", policy="exact", confirm="new")
        self.tick("not_empty")

    def test_small_updates_transfer_only_new_history_in_both_directions(self):
        size = 256 * 1024
        (self.work / "archive").write_bytes(os.urandom(size))
        self.commit("shared base")
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True, branches="main", tags="no")
        self.tick("preview")
        self.control("approve")
        self.tick("synced")
        self.assertGreater(self.http.pushes[-1], size)
        advanced = self.commit("advance")
        git(self.work, "push", str(self.bare), "main")
        self.control("sync")
        self.tick("synced")
        self.assertLess(self.http.pushes[-1], size // 10)
        self.assertEqual(git(self.remote, "rev-parse", "main"), advanced)
        self.control("remove")

        self.configure(direction="pull")
        self.add(operator=True, branches="main", tags="no")
        self.tick("preview")
        self.control("approve")
        self.tick("unchanged")
        self.assertGreater(self.http.fetches[-1][1], size)
        local = git(self.work, "commit-tree", "HEAD^{tree}", "-p", advanced, "-m", "local only")
        git(self.work, "push", str(self.bare), f"{local}:refs/heads/other")
        final = self.commit("next")
        git(self.work, "push", str(self.remote), "main")
        self.control("sync")
        self.tick("synced")
        request, length = self.http.fetches[-1]
        self.assertIn(f"have {advanced}".encode(), request)
        self.assertNotIn(local.encode(), request)
        self.assertLess(length, size // 10)
        self.assertEqual(git(self.bare, "rev-parse", "main"), final)
        self.assertEqual(git(self.bare, "rev-parse", "other"), local)
        git(self.bare, "fsck", "--strict")

    def test_pull_timer_preserve_independent_fast_forward_and_observation(self):
        self.incoming(interval="3600")
        row = self.tick("synced")
        self.assertTrue(row["next_at"])
        self.assertEqual(git(self.bare, "rev-parse", "v1"), self.tag)
        self.assertEqual(LatestChange.objects.get().kind, "push")
        self.assertFalse(PendingReceive.objects.exists())
        count = len(self.http.calls)
        self.tick("synced")
        self.assertEqual(len(self.http.calls), count)
        git(self.bare, "branch", "notes", self.first)
        self.commit("second")
        git(self.work, "push", str(self.remote), "main", "main:refs/heads/notes")
        with patch.object(timezone, "now", return_value=timezone.now() + timedelta(hours=2)):
            self.tick("conflict")
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.first)
        self.assertEqual(git(self.bare, "rev-parse", "notes"), self.first)

    def test_approval_rechecks_and_protection(self):
        self.incoming()
        self.commit("after approval")
        git(self.work, "push", str(self.remote), "main")
        self.assertEqual(self.tick("preview")["state"], "review")
        self.assertEqual(git(self.bare, "for-each-ref"), "")
        self.control("approve")
        MergePolicy.objects.create(repo_id=self.rid, branch="main", protected=True, version=1)
        self.tick("protected")
        self.assertEqual(git(self.bare, "for-each-ref"), "")

    def test_recover_admitted_local_before_and_after_and_discovery_fence(self):
        self.incoming()
        with (
            patch.object(objects, "publish", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        self.assertTrue(PendingReceive.objects.exists())
        self.assertEqual(MirrorAttempt.objects.get().outcome, "pending")
        with self.assertRaises(IntegrityError), transaction.atomic():
            MirrorAttempt.objects.update(plan={})
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT OR REPLACE INTO hosting_mirrorattempt SELECT * FROM hosting_mirrorattempt"
            )
        for action in ("remove", "pause", "preview"):
            self.error(
                self.post(
                    self.owner,
                    f"{self.path}/1/{action}",
                    request_id=key(),
                    version=str(self.item()["version"]),
                ),
                409,
                "mirror_busy",
            )
        for flag in ([], ["--accept-gap"]):
            error = io.StringIO()
            with self.assertRaises(CommandError):
                call_command(
                    "refresh_discovery", str(self.rid), *flag, stderr=error, stdout=io.StringIO()
                )
            self.assertIn(f"sync_mirrors {self.rid}", error.getvalue())
        with (
            locked(Repository.objects.get()) as work,
            self.assertRaisesRegex(Problem, "sync_mirrors"),
        ):
            merges.ensure_resolved(work)
        self.assertTrue(PendingReceive.objects.exists())
        calls = len(self.http.calls)
        self.tick("interrupted")
        self.assertFalse(PendingReceive.objects.exists())
        self.assertIsNone(Mirror.objects.get().baseline)
        self.assertEqual(len(self.http.calls), calls)
        self.control("preview")
        self.tick("preview")
        self.control("approve")
        with (
            patch.object(worker, "local_outcome", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.first)
        self.assertTrue(PendingReceive.objects.exists())
        self.assertEqual(self.tick("verified")["state"], "paused")
        self.assertFalse(PendingReceive.objects.exists())
        self.assertEqual(LatestChange.objects.get().kind, "push")
        self.assertEqual(Mirror.objects.get().baseline["refs/heads/main"], self.first)

    def test_interrupted_check_and_disarm_without_network(self):
        self.add(operator=True)
        with (
            patch.object(transport.Peer, "listing", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        self.tick("interrupted")
        self.assertFalse(self.http.calls)
        self.control("remove")
        self.incoming()
        with (
            patch.object(objects, "publish", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        calls = len(self.http.calls)
        for _ in range(2):
            call_command("disarm_mirrors", stdout=io.StringIO())
            self.assertEqual(self.item()["result"], "uncertain")
            self.assertFalse(Mirror.objects.last().approval)
            self.assertEqual(MirrorAttempt.objects.get().outcome, "uncertain")
        self.assertEqual(len(self.http.calls), calls)
        self.control("preview")
        self.tick("preview")
        self.control("approve")
        call_command("disarm_mirrors", stdout=io.StringIO())
        self.assertEqual(self.item()["result"], "restored")
        self.assertFalse(Mirror.objects.last().approval)

    def test_push_recovery_and_reconnect_preserve_baseline(self):
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True)
        self.tick("preview")
        self.control("approve")
        with (
            patch.object(worker, "remote_outcome", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.first)
        self.tick("verified")
        self.assertEqual(sum(path.endswith("/git-receive-pack") for _, path in self.http.calls), 1)
        self.configure(generation=2)
        self.assertFalse(self.item()["available"])
        (target,) = self.listing()["remotes"]
        self.control(
            "reconnect",
            confirm="preview",
            url=target["url"],
            revision=target["revision"],
            username="",
            token="",
        )
        self.tick("preview")
        self.control("approve")
        self.tick("unchanged")
        self.commit("next")
        git(self.work, "push", str(self.bare), "main")
        self.control("sync")
        with (
            patch.object(transport.Peer, "push", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        self.configure(generation=3)
        calls = len(self.http.calls)
        self.tick("uncertain")
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual(Mirror.objects.get().baseline["refs/heads/main"], self.first)

    def test_interruption_with_stale_git_lock_preserves_evidence(self):
        self.incoming()
        with (
            patch.object(worker, "local_outcome", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        stale = self.bare / "refs/heads/main.lock"
        stale.touch()
        self.tick("uncertain")
        self.assertTrue(stale.exists())
        self.assertIsNone(Mirror.objects.get().baseline)

    def test_revalidate_configuration_at_admission(self):
        self.incoming()
        admit = worker.admit

        def rotate(*args):
            self.configure(generation=2)
            return admit(*args)

        with patch.object(worker, "admit", side_effect=rotate):
            self.tick("unavailable")
        self.assertFalse(MirrorAttempt.objects.exists())
        self.assertEqual(git(self.bare, "for-each-ref"), "")

    def test_hybrid_public_only_and_custom_connection(self):
        self.mode("hybrid")
        store = RepositoryMode.objects.get().store
        hybrid = self.root / "hybrid" / (store + ".git")
        git(self.work, "push", str(hybrid), "main")
        hidden = self.commit("excluded")
        git(self.work, "push", str(hybrid), "HEAD:refs/git-platform/proposals/test")
        git(self.work, "push", str(hybrid), "HEAD:refs/git-platform/merges/1/result")
        self.add(
            direction="push",
            url="https://" + mirror_peer.HOST + mirror_peer.PATH,
            username=self.target["username"],
            token=self.target["token"],
        )
        with patch.object(
            transport, "lookup", return_value=[mirror_peer.ADDRESS, "2606:4700:4700::1111"]
        ):
            self.tick("preview")
            self.control("approve")
            self.tick("synced")
        self.assertNotIn(
            hidden,
            git(self.remote, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"),
        )
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.first)

    def test_exact_push_declines_racing_destination_even_if_outside_selection(self):
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True, policy="exact", confirm="new", branches="main", tags="no")
        self.tick("preview")
        self.control("approve")
        git(self.work, "push", str(self.remote), "refs/tags/v1")
        self.tick("not_empty")
        self.assertEqual(git(self.remote, "branch", "--list"), "")

    def test_lost_ack_and_local_writer_released_during_push(self):
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True)
        self.tick("preview")
        self.control("approve")
        send = transport.Peer.push

        def lost(peer, changes, pack):
            with locked(Repository.objects.get(), deadline=0):
                send(peer, changes, pack)
            raise TimeoutError

        with patch.object(transport.Peer, "push", lost):
            self.tick("verified")
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.first)

    def test_interruption_during_pull_checks_mixed_result(self):
        self.incoming()
        with (
            patch.object(worker, "local_outcome", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            self.tick()
        git(self.bare, "update-ref", "-d", "refs/heads/release")
        self.tick("uncertain")
        self.assertIsNone(Mirror.objects.get().baseline)
        self.assertEqual(git(self.bare, "branch", "--list", "release"), "")

    def test_preserve_stops_whole_batch_on_remote_deletion(self):
        self.incoming()
        self.tick("synced")
        self.commit("advance")
        git(self.work, "push", str(self.remote), "main", ":refs/heads/release")
        self.control("sync")
        self.tick("conflict")
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.first)
        self.assertEqual(git(self.bare, "rev-parse", "release"), self.first)

    def test_exact_pull_protects_default_and_remembers_deletions(self):
        self.incoming(policy="exact", confirm="new")
        self.tick("synced")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/release")
        git(self.work, "push", str(self.remote), ":refs/heads/release")
        self.control("sync")
        self.tick("protected")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        self.control("preview")
        self.tick("preview")
        self.control("approve")
        self.tick("synced")
        self.assertIsNone(Mirror.objects.get().baseline["refs/heads/release"])
        git(self.bare, "branch", "release", self.first)
        self.control("sync")
        self.tick("conflict")

    def test_no_atomic_capability_no_fallback_and_single_update_allowed(self):
        git(self.remote, "config", "receive.advertiseAtomic", "false")
        git(self.work, "push", str(self.bare), "main", "release")
        self.add(operator=True)
        self.tick("unavailable")
        self.assertEqual(git(self.remote, "for-each-ref"), "")
        self.control("remove")
        self.add(operator=True, branches="main")
        self.tick("preview")
        self.control("approve")
        self.tick("synced")
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.first)

    def test_approval_covers_unshown_changes_and_empty_baseline(self):
        self.add(operator=True)
        self.tick("preview")
        self.control("approve")
        self.tick("unchanged")
        self.assertEqual(Mirror.objects.get().baseline, {})
        git(self.work, "push", str(self.remote), "main")
        second = self.commit("new branch")
        git(self.work, "push", str(self.bare), "main")
        self.control("sync")
        self.tick("conflict")
        self.control("remove")
        for number in range(30):
            git(self.bare, "branch", f"feature-{number:02d}", second)
        self.add(operator=True)
        before = self.tick("preview")
        self.assertEqual(len(before["changes"]), 25)
        self.assertEqual(before["total"], 31)
        self.control("approve")
        self.commit("changed outside examples")
        git(self.work, "push", str(self.bare), "main")
        after = self.tick("preview")
        self.assertEqual(after["changes"], before["changes"])
        self.assertNotEqual(after["digest"], before["digest"])
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.first)

    def test_refuses_missing_branch_and_local_symbolic_ref(self):
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True, branches="missing")
        self.tick("missing_source")
        self.control("remove")
        git(self.bare, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
        self.add(operator=True)
        self.tick("remote_error")
        self.assertEqual(git(self.remote, "for-each-ref"), "")

    def test_operator_rotation_before_network_does_not_send(self):
        git(self.work, "push", str(self.bare), "main")
        self.add(operator=True)
        stage = objects.stage

        def rotate(*args):
            stage(*args)
            self.configure(generation=2)

        with patch.object(objects, "stage", side_effect=rotate):
            self.tick("unavailable")
        self.assertFalse(self.http.calls)


class ConcurrentWorkerTests(TransactionTestCase):
    def test_worker_claim_committed_before_dns_and_ongoing_link_rejects_controls(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            data = path / "data"
            data.mkdir(mode=0o700)
            vault = path / "vault"
            vault.mkdir(mode=0o700)
            with (
                override_settings(DATA=data),
                patch.dict(os.environ, GIT_PLATFORM_MIRROR_VAULT=str(vault)),
            ):
                user = User.objects.create_user("lab")
                repo = Repository.objects.create(owner=user, name="relay", ready=True)
                git(data, "init", "--bare", "-b", "main", f"repos/{repo.pk}.git")
                owner = client_for("lab")
                endpoint = f"/api/v1/repos/{repo.pk}/mirrors"
                # TransactionTestCase flush cannot delete immutable HTTP receipts.
                url = EXAMPLES["custom"]["url"]
                queued = Mirror(
                    repo=repo,
                    owner=user,
                    mode="private",
                    mode_version=1,
                    visibility_version=0,
                    direction="pull",
                    policy="preserve",
                    tags=False,
                    on_push=False,
                    interval=0,
                    url=url,
                    canonical=url.removesuffix(".git"),
                )
                queued.revision = connections.custom(queued).revision
                queued.save()
                link = queued.pk
                started = Event()
                release = Event()

                def resolver(host, deadline):
                    self.assertFalse(connection.in_atomic_block)
                    started.set()
                    self.assertTrue(release.wait(5))
                    raise TimeoutError

                def run():
                    try:
                        return list(worker.scan(repo.pk))
                    finally:
                        connection.close()

                with (
                    patch.object(transport, "lookup", side_effect=resolver),
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    task = pool.submit(run)
                    try:
                        self.assertTrue(started.wait(5))
                        with self.assertRaises(CommandError):
                            list(worker.scan(repo.pk))
                        row = Mirror.objects.get(pk=link)
                        self.assertEqual(row.state, "checking")
                        with locked(repo, deadline=0):
                            result = owner.post(
                                f"{endpoint}/{link}/remove",
                                dict(version=str(row.version), request_id=key()),
                                content_type="application/json",
                            )
                            self.assertEqual(result.json()["code"], "mirror_busy")
                    finally:
                        release.set()
                    self.assertEqual(task.result(timeout=5), [(link, "paused", "remote_error")])
