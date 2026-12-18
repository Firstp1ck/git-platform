"""Approved LFS transfers over the job and worker HTTP boundaries."""

import hashlib
import json
from unittest.mock import patch

from django.core.handlers.wsgi import WSGIRequest
from django.test import SimpleTestCase, override_settings

from hosting.actions import source_lfs, source_snapshot
from hosting.errors import JSON_LIMIT

from . import test_actions_source_gateway as gateway
from . import test_actions_source_grants as grants
from .base import git
from .test_actions_source_approvals import SourceApprovalCase

MEDIA = "application/vnd.git-lfs+json"
DATA = b"asset\x00\xff"
OID = hashlib.sha256(DATA).hexdigest()
ITEM = {"oid": OID, "size": len(DATA)}
BATCH = {"operation": "download", "objects": [ITEM]}


@override_settings(ACTIONS_ENABLED=True)
class TransferTests(SourceApprovalCase):
    enroll = grants.SourceGrantTests.enroll
    poll = grants.SourceGrantTests.poll
    sup_post = grants.SourceGrantTests.sup_post
    dispatch = grants.SourceGrantTests.dispatch
    start = grants.SourceGrantTests.start
    ready = grants.SourceGrantTests.ready
    issue = grants.SourceGrantTests.issue
    count = grants.SourceGrantTests.count
    refused = grants.SourceGrantTests.refused

    def setUp(self):
        super().setUp()
        pointer = (
            f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize {len(DATA)}\n"
        )
        self.base = self.commit_files({"asset": pointer}, branch="assets")
        git(self.work, "push", str(self.source_bare), "HEAD:refs/heads/main")
        self.pins["source_commit"] = self.base
        self.ready()
        self.prefix = self.remote + "/info/lfs/objects/"
        self.batch = self.prefix + "batch"
        self.object = self.prefix + OID
        self.file = self.source_bare / "lfs" / "objects" / OID[:2] / OID[2:4] / OID
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(DATA)

    def post_batch(self, payload=BATCH, media=MEDIA, headers=None):
        return self.client.post(
            self.batch,
            json.dumps(payload).encode(),
            content_type=media,
            **(self.headers if headers is None else headers),
        )

    def test_download(self):
        response = self.post_batch(
            dict(
                BATCH,
                transfers=["basic", "ssh"],
                hash_algo="sha256",
                ref={"name": "refs/heads/main"},
            ),
            MEDIA + "; charset=utf-8",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Content-Type"], MEDIA)
        self.assertIn("no-store", response["Cache-Control"])
        action = {"download": {"href": "http://127.0.0.1:8000" + self.object}}
        self.assertEqual(
            response.json(), {"transfer": "basic", "objects": [dict(ITEM, actions=action)]}
        )
        response = self.client.get(self.object, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, DATA)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["X-Content-SHA256"], OID)
        self.assertIn("no-store", response["Cache-Control"])
        self.count(3)

    @override_settings(HTTPS_ORIGIN="https://source.example", ALLOWED_HOSTS=["source.example"])
    def test_https_link(self):
        response = self.post_batch(headers=dict(self.headers, HTTP_HOST="source.example"))
        href = response.json()["objects"][0]["actions"]["download"]["href"]
        self.assertEqual(href, "https://source.example" + self.object)

    def test_only_approved_pointer_and_size(self):
        other = hashlib.sha256(b"other").hexdigest()
        pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{other}\nsize 5\n"
        self.commit_files({"asset": pointer}, branch="assets")
        git(self.work, "push", str(self.source_bare), "HEAD:refs/heads/main")
        foreign = self.source_bare / "lfs" / "objects" / other[:2] / other[2:4] / other
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_bytes(b"other")
        items = [dict(ITEM, size=0), {"oid": other, "size": 5}, ITEM]
        result = self.post_batch(dict(BATCH, objects=items, ref={"name": "refs/heads/main"}))
        wrong, moved, pinned = result.json()["objects"]
        for item in (wrong, moved):
            self.assertNotIn("actions", item)
            self.assertEqual(item["error"]["code"], 404)
        self.assertIn("download", pinned["actions"])
        self.refused(self.client.get(self.prefix + other, **self.headers), 404)
        self.assertEqual(self.client.get(self.object, **self.headers).content, DATA)

    def test_missing_corrupt_and_wrong_length(self):
        self.file.unlink()
        self.assertIn("actions", self.post_batch().json()["objects"][0])
        for data in (None, b"x" * len(DATA), DATA + b"x", DATA[:-1]):
            if data is not None:
                self.file.write_bytes(data)
            response = self.client.get(self.object, **self.headers)
            self.refused(response, 404)
            self.assertNotIn(DATA, response.content)

    def test_separate_credentials_and_owner_agreement(self):
        newer = self.approved_source()["id"]
        with patch.object(source_snapshot, "snapshot") as snapshot:
            for headers in (
                {},
                self.auth,
                {"HTTP_AUTHORIZATION": "Bearer " + self.running.runtime_token},
            ):
                self.refused(self.post_batch(headers=headers), 401)
                self.refused(self.client.get(self.object, **headers), 401)
            other = self.object.replace(self.url, f"/_actions/sources/{newer}")
            self.refused(self.client.get(other, **self.headers), 401)
            self.write(f"{self.consumer_url}/{self.approval}/revoke")
            self.refused(self.post_batch())
            self.refused(self.client.get(self.object, **self.headers))
            snapshot.assert_not_called()

    def test_loss_while_reading_body(self):
        read = WSGIRequest.read

        def revoke(request, *args, **kwargs):
            data = read(request, *args, **kwargs)
            if request.path == self.batch:
                self.write(f"{self.source_url}/{self.approval}/revoke", self.member)
            return data

        with (
            patch.object(WSGIRequest, "read", revoke),
            patch.object(source_snapshot, "snapshot") as snapshot,
        ):
            self.refused(self.post_batch())
            snapshot.assert_not_called()
        self.count(2)

    def test_loss_after_storage_read(self):
        read = source_lfs.read_object

        def deactivate(*args, **kwargs):
            data = read(*args, **kwargs)
            self.member_user.is_active = False
            self.member_user.save(update_fields=["is_active"])
            return data

        with patch.object(source_lfs, "read_object", deactivate):
            self.refused(self.client.get(self.object, **self.headers))
        self.count(2)

    def test_methods_paths_and_input(self):
        with patch.object(source_snapshot, "snapshot") as snapshot:
            for method, path in (
                ("GET", self.batch),
                ("POST", self.object),
                ("HEAD", self.object),
                ("GET", self.object + "?service=git-upload-pack"),
                ("GET", self.prefix + OID.upper()),
                ("GET", self.object + "/"),
                ("POST", self.batch + "?q=1"),
                ("GET", self.object.replace("sources/", "sources/0")),
            ):
                self.assertEqual(self.client.generic(method, path, **self.headers).status_code, 404)
            for fields in (
                {"operation": "upload"},
                {"hash_algo": "sha1"},
                {"extra": 1},
                {"transfers": ["ssh"]},
                {"transfers": "basic"},
                {"transfers": ["basic", None]},
                {"ref": {"name": "refs/../main"}},
                {"ref": {}},
                {"objects": []},
                {"objects": [ITEM] * 101},
                {"objects": [dict(ITEM, oid=OID.upper())]},
                {"objects": [dict(ITEM, size=True)]},
                {"objects": [dict(ITEM, size=-1)]},
                {"objects": [dict(ITEM, size=1.0)]},
                {"objects": [dict(ITEM, extra=True)]},
            ):
                with self.subTest(fields=fields):
                    self.refused(self.post_batch(BATCH | fields), 400)
            for media in ("application/json", MEDIA + "; charset=ascii", MEDIA + "; x=1"):
                self.refused(self.post_batch(media=media), 400)
            for raw in (
                b"\xff",
                b"[]",
                json.dumps(BATCH).replace('"size":', '"size":0,"size":').encode(),
            ):
                self.refused(
                    self.client.post(self.batch, raw, content_type=MEDIA, **self.headers), 400
                )
            self.refused(
                self.client.post(
                    self.batch, b" " * (JSON_LIMIT + 1), content_type=MEDIA, **self.headers
                ),
                413,
            )
            snapshot.assert_not_called()


class GatewayTests(SimpleTestCase):
    setUp = gateway.SourceGatewayTests.setUp
    request = gateway.SourceGatewayTests.request
    prefix = gateway.SOURCE + "snapshot.git/info/lfs/objects/"

    def send(self, item):
        self.payload = json.dumps({"transfer": "basic", "objects": [item]}).encode()
        return self.request(self.prefix + "batch", body=json.dumps(BATCH).encode())

    def test_https_origin(self):
        target = self.prefix + OID
        for configured, expected in (
            ("https://SOURCE.example", "https://source.example"),
            ("https://source.example:443", "https://source.example"),
            ("https://SOURCE.example:8443", "https://source.example:8443"),
        ):
            with self.subTest(origin=configured):
                self.gateway.control_plane_url = configured
                with patch.object(
                    gateway.actions_runtime,
                    "HTTPSConnection",
                    side_effect=lambda host, timeout: gateway.HTTPConnection(
                        self.origin.removeprefix("http://"), timeout=timeout
                    ),
                ):
                    status, _, data = self.send(
                        dict(ITEM, actions={"download": {"href": expected + target}})
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(
                        json.loads(data)["objects"][0]["actions"]["download"]["href"],
                        self.local + target,
                    )
                    other = "https://source.example:8444"
                    self.assertEqual(
                        self.send(dict(ITEM, actions={"download": {"href": other + target}}))[0],
                        502,
                    )

    def test_local_only(self):
        target = self.prefix + OID
        status, headers, data = self.send(
            dict(ITEM, actions={"download": {"href": self.origin + target}})
        )
        self.assertEqual(status, 200)
        self.assertNotIn("Location", headers)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(
            json.loads(data)["objects"][0]["actions"], {"download": {"href": self.local + target}}
        )
        self.payload = DATA
        self.assertEqual(self.request(self.local + target)[2], DATA)
        self.assertEqual(self.requests[-1][1], target)
        self.assertEqual(self.requests[-1][2]["Authorization"], "Bearer " + gateway.TOKEN)
        error = dict(ITEM, error={"code": 404, "message": "Object unavailable."})
        self.assertEqual(json.loads(self.send(error)[2])["objects"], [error])

    def test_fail_closed(self):
        url = self.origin + self.prefix + OID
        for href in (
            url.replace("http:", "https:"),
            url.replace("/42/", "/43/"),
            url.replace(OID, "a" * 64),
            url + "?token=x",
            url + "#x",
            url.replace("://", "://user@"),
            self.local + self.prefix + OID,
            url.replace("/objects/", "/objects/../objects/"),
            None,
            "https://example.org/",
        ):
            status, headers, data = self.send(dict(ITEM, actions={"download": {"href": href}}))
            self.assertEqual(status, 502)
            self.assertNotIn("Location", headers)
            self.assertNotIn(OID.encode(), data)
        for item in (
            dict(ITEM, actions={"download": {"href": url, "header": {"Authorization": "x"}}}),
            dict(ITEM, actions={"upload": {"href": url}}),
            dict(ITEM, error={"code": 404, "message": url}),
        ):
            self.assertEqual(self.send(item)[0], 502)
        self.payload = b'{"transfer":"basic","objects":[]}'
        self.assertEqual(self.request(self.prefix + "batch", body=b"{}")[0], 502)
        self.status = 403
        self.assertEqual(self.send(dict(ITEM, actions={"download": {"href": url}}))[0], 502)
        self.status = 200
        self.location = self.origin + "/_actions/runtime/blob/signed"
        self.assertEqual(self.send(dict(ITEM, actions={"download": {"href": url}}))[0], 502)
