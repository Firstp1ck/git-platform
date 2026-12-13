import base64
import hashlib
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction

from hosting import files, sources
from hosting.models import Audit, FileContent, Package, PackageToken, Receipt, StoredFile

from .base import git
from .test_accounts import (
    NEW_PASSWORD,
    PASSWORD,
    RECOVER,
    RECOVERY,
    TOKENS,
    bearer,
    issuance,
    sign_in,
)
from .test_reviews import ReviewCase, key

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/fixtures/distribution.json").read_text()
)
PACKAGE_TOKENS = "/api/v1/account/package-tokens"
BODY = base64.b64decode(EXAMPLES["body_base64"])
DIGEST = EXAMPLES["upload"]["sha256"]


def header(data):
    raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def send(client, url, data, body=BODY, **extra):
    return client.post(
        url,
        body,
        content_type="application/octet-stream",
        HTTP_X_UPLOAD_METADATA=header(data),
        **extra,
    )


def issue_token(session, scope, route=PACKAGE_TOKENS, password=PASSWORD):
    response = session.post(
        route, data=issuance(scope, password=password), content_type="application/json"
    )
    return bearer(response.json()["token"])


class DistributionCase(ReviewCase):
    def setUp(self):
        super().setUp()
        self.tag = "build/v1"
        git(self.bare, "tag", "-a", "inner", self.head, "-m", "inner")
        git(self.bare, "tag", "-a", self.tag, "refs/tags/inner", "-m", "outer")
        self.oid = git(self.bare, "rev-parse", "refs/tags/" + self.tag)
        self.releases = self.url + "/releases"
        self.packages = self.url + "/packages"
        self.release = dict(
            request_id=key(),
            tag=self.tag,
            oid=self.oid,
            title="First build",
            notes="Includes the retry fix.",
            visibility="private",
        )
        self.package = dict(EXAMPLES["package_upload"], oid=self.head)
        self.asset = {
            field: self.package[field] for field in ("filename", "size", "sha256", "visibility")
        }
        self.asset["request_id"] = key()
        self.issue = self.url + "/issues/1"
        self.attachments = self.issue + "/attachments"
        self.upload = dict(EXAMPLES["upload"], target="issue", target_id="1")

    def new_issue(self):
        response = self.post(
            self.owner, self.url + "/issues", body="", title="Example", request_id=key()
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["number"]

    def create_release(self):
        response = self.post(self.owner, self.releases, **self.release)
        self.assertEqual(response.json(), {"id": 1})
        return self.releases + "/1/assets"

    def visibility(self, value):
        response = self.post(
            self.owner,
            self.url + "/visibility",
            request_id=key(),
            visibility=value,
            confirm="lab/relay",
        )
        self.assertEqual(response.json(), {"ok": True})

    def content(self, client, path):
        response = client.get(path + "/content")
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertEqual(response.content, BODY)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["Content-Length"], "3")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="build.bin"')
        self.assertEqual(response["X-Content-SHA256"], DIGEST)
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", response["Cache-Control"])

    def blocked(self, sql, args=()):
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as db:
            db.execute(sql, args)


class SourceTests(DistributionCase):
    def test_review_can_pin_a_long_branch_without_widening_package_sources(self):
        name = "/".join(["segment" * 30] * 5)
        git(self.bare, "branch", name, self.head)
        result = self.member.get(self.url + "/branch", {"name": name})
        self.assertEqual(result.json(), {"name": name, "oid": self.head})
        package = dict(self.package, kind="branch", ref=name)
        self.error(send(self.owner, self.packages, package), 400, "invalid_input")
        too_long = "/".join(["segment" * 30] * 20)
        self.error(self.member.get(self.url + "/branch", {"name": too_long}), 400, "invalid_input")

    def test_branch_pin_is_independent_of_unreadable_tree_and_branch_list(self):
        (self.work / "bad\udcff").write_bytes(BODY)
        tip = self.push()
        (self.bare / "refs/heads" / "bad\udcff").write_text(tip + "\n")
        git(self.bare, "tag", "fix/http", self.base)
        self.error(self.owner.get(self.url + "/branches"), 400, "invalid_input")
        self.error(
            self.owner.get(self.url + "/tree", {"ref": "fix/http", "path": ""}),
            400,
            "invalid_input",
        )
        url = self.url + "/branch"
        self.error(self.member.get(url, {"name": "inner"}), 404, "ref_not_found")
        self.assertEqual(
            self.member.get(url, {"name": "fix/http"}).json(), {"name": "fix/http", "oid": tip}
        )
        self.assertEqual(
            send(self.owner, self.packages, dict(self.package, oid=tip)).json(), {"id": 1}
        )

    def test_fork_inherits_refs_without_publications_files_or_credentials(self):
        self.visibility("public")
        self.release["visibility"] = self.package["visibility"] = "public"
        self.create_release()
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        credential = issue_token(sign_in("alex"), "download")
        result = self.post(self.member, self.url + "/forks", name="copy", request_id=key())
        self.assertEqual(result.json(), {"id": 2})
        target = "/api/v1/repos/2"
        tag = self.member.get(target + "/tag", {"name": self.tag}).json()
        self.assertEqual(tag["oid"], self.oid)
        self.assertIsNone(tag["release_id"])
        for collection in ("/packages", "/releases"):
            self.assertEqual(
                self.member.get(target + collection).json(), {"items": [], "next": None}
            )
        self.error(credential.get(target + "/packages"), 404, "repository_not_found")
        self.error(self.member.get(target + "/packages/1/content"), 404, "not_found")

    def test_multibyte_tag_limit_and_unsupported_names(self):
        name = ("é" * 100 + "/") * 5 + "a" * 19
        self.assertEqual(len(name.encode()), 1024)
        git(self.bare, "tag", name, self.head)
        data = dict(self.package, ref=name, kind="tag")
        self.assertEqual(send(self.owner, self.packages, data).json(), {"id": 1})
        self.assertEqual(self.owner.get(self.packages + "/1").json()["source"]["name"], name)
        self.error(self.owner.get(self.url + "/tag", {"name": name + "b"}), 400, "invalid_input")
        (self.bare / "refs/tags" / "bad\udcff").write_text(self.head + "\n")
        self.error(self.owner.get(self.url + "/tags"), 400, "invalid_input")
        self.assertEqual(
            self.owner.get(self.url + "/tag", {"name": name}).json()["commit"], self.head
        )

    def test_packed_nested_tags_exact_source_browse_and_release_matching(self):
        git(self.bare, "branch", self.tag, self.base)
        git(self.bare, "tag", "latest", self.head)
        git(self.bare, "tag", "manual", self.head + ":notes.txt")
        git(self.bare, "tag", "-a", "tree", self.head + "^{tree}", "-m", "files")
        git(self.bare, "pack-refs", "--all")
        tags = self.owner.get(self.url + "/tags").json()["items"]
        self.assertEqual(
            [tag["name"] for tag in tags], [self.tag, "inner", "latest", "manual", "tree"]
        )
        self.assertEqual(
            tags[0], dict(EXAMPLES["tag"], oid=self.oid, commit=self.head, release_id=None)
        )
        self.assertEqual(
            tags[2], dict(EXAMPLES["tags"]["items"][1], oid=self.head, commit=self.head)
        )
        self.assertEqual(tags[3]["target_kind"], "blob")
        self.assertEqual(tags[4]["target_kind"], "tree")
        tag = self.url + "/tag"
        for item in tags[3:]:
            self.assertIsNone(item["commit"])
            pinned = dict(name=item["name"], oid=item["oid"], path="")
            self.error(self.owner.get(tag + "/tree", pinned), 409, "source_unavailable")
            self.error(
                self.post(
                    self.owner,
                    self.releases,
                    **dict(self.release, tag=item["name"], oid=item["oid"]),
                ),
                409,
                "source_unavailable",
            )
        pin = dict(name=self.tag, oid=self.oid, path="")
        self.assertEqual(
            self.member.get(tag + "/tree", pin).json(), dict(EXAMPLES["tree"], oid=self.head)
        )
        self.assertEqual(
            self.member.get(tag + "/blob", dict(pin, path="notes.txt")).json(),
            dict(EXAMPLES["blob"], oid=self.head),
        )
        self.create_release()
        self.assertEqual(
            self.owner.get(tag, {"name": self.tag}).json(), dict(tags[0], release_id=1)
        )
        git(self.bare, "tag", "-f", "-a", self.tag, self.head, "-m", "new annotation")
        current = self.owner.get(tag, {"name": self.tag}).json()
        self.assertNotEqual(current["oid"], self.oid)
        self.assertIsNone(current["release_id"])
        self.error(self.owner.get(tag + "/tree", pin), 409, "revision_changed")
        self.assertEqual(self.owner.get(self.releases + "/1").json()["source_state"], "moved")
        git(self.bare, "tag", "-d", self.tag)
        self.error(self.owner.get(tag + "/tree", pin), 404, "ref_not_found")
        self.assertEqual(self.owner.get(self.releases + "/1").json()["source_state"], "missing")
        self.create_release()
        self.error(
            self.post(self.owner, self.releases, **dict(self.release, request_id=key())),
            404,
            "ref_not_found",
        )

    def test_name_validation_and_exact_lookup_after_tag_limit(self):
        url = self.url + "/tag"
        for name in ("", "a..b", "inner^{}", "refs/tags/inner~", "é" * 513):
            self.error(self.owner.get(url, {"name": name}), 400, "invalid_input")
        self.error(self.owner.get(url + "?name=%FF"), 400, "invalid_input")
        self.error(self.owner.get(url + "?name=inner&name=inner"), 400, "invalid_input")
        self.error(self.owner.get(url, {"name": "build"}), 404, "ref_not_found")
        git(self.bare, "tag", "版本/+x", self.head)
        self.assertEqual(self.owner.get(url, {"name": "版本/+x"}).json()["commit"], self.head)
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "update-ref", "--stdin"],
            cwd=self.bare,
            input="".join(f"create refs/tags/t{i} {self.head}\n" for i in range(1000)),
            text=True,
            check=True,
            timeout=10,
        )
        self.error(self.owner.get(self.url + "/tags"), 413, "limit_exceeded")
        self.assertEqual(self.owner.get(url, {"name": "t999"}).json()["oid"], self.head)

    def test_publications_download_independent_of_source_and_audit_subjects(self):
        assets = self.create_release()
        detail = self.releases + "/1"
        release = self.member.get(detail).json()
        self.assertEqual(
            release,
            dict(
                EXAMPLES["release"],
                id=1,
                created_at=release["created_at"],
                source=dict(EXAMPLES["release"]["source"], oid=self.oid, commit=self.head),
            ),
        )
        self.assertEqual(
            self.member.get(self.releases).json()["items"],
            [{k: v for k, v in release.items() if k not in ("notes", "source_state")}],
        )
        self.error(
            self.post(self.owner, self.releases, **dict(self.release, request_id=key())),
            409,
            "publication_exists",
        )
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 1})
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 1})
        self.error(
            send(self.owner, assets, dict(self.asset, request_id=key())), 409, "publication_exists"
        )
        self.assertEqual(
            send(
                self.owner, assets, dict(self.asset, request_id=key(), filename="Build.bin")
            ).json(),
            {"id": 2},
        )
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        self.error(
            send(self.owner, self.packages, dict(self.package, request_id=key())),
            409,
            "publication_exists",
        )
        events = Audit.objects.order_by("id").values_list("action", "subject")
        self.assertEqual(
            list(events)[-4:],
            [
                ("Publish release", "1"),
                ("Add release asset", "1"),
                ("Add release asset", "2"),
                ("Publish package", "1"),
            ],
        )
        package = self.packages + "/1"
        row = self.member.get(package).json()
        expected = EXAMPLES["package"]
        self.assertEqual(
            row,
            dict(
                expected,
                id=1,
                source_state="current",
                created_at=row["created_at"],
                source=dict(expected["source"], oid=self.head, commit=self.head),
                file=dict(expected["file"], id=3, created_at=row["created_at"]),
            ),
        )
        resolve = self.url + "/package?name=relay&version=1.0.0"
        self.assertEqual(self.member.get(resolve).json(), row)
        self.error(self.owner.get(self.packages + "/3/content"), 404, "not_found")
        self.error(self.owner.get(self.releases + "/2/assets/1/content"), 404, "not_found")
        git(self.bare, "update-ref", "refs/heads/fix/http", self.base)
        self.assertEqual(self.owner.get(package).json()["source_state"], "moved")
        self.error(
            send(self.owner, self.packages, dict(self.package, version="2", request_id=key())),
            409,
            "revision_changed",
        )
        git(self.bare, "branch", "-D", "fix/http")
        self.assertEqual(self.owner.get(resolve).json()["source_state"], "missing")
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        self.bare.rename(self.root / "offline")
        self.error(self.owner.get(package), 503, "service_unavailable")
        self.error(self.owner.get(detail), 503, "service_unavailable")
        self.visibility("public")
        for path in (assets + "/1", package):
            self.content(self.client, path)
        self.assertEqual(self.client.get(self.packages).json()["items"][0]["file"], row["file"])
        self.visibility("private")
        self.error(self.client.get(package + "/content"), 401, "auth_required")

    def test_validation_publication_audience_replay_and_visibility_interval(self):
        for change in (
            dict(title=" "),
            dict(title="x" * 201),
            dict(notes="x" * 16001),
            dict(visibility="other"),
            dict(oid="0"),
        ):
            self.error(
                self.post(self.owner, self.releases, **dict(self.release, **change)),
                400,
                "invalid_input",
            )
        for change in (
            dict(name="Build"),
            dict(version="."),
            dict(kind="other"),
            dict(ref="a" * 1025),
            dict(oid="A" * 40),
        ):
            self.error(
                send(self.owner, self.packages, dict(self.package, **change)), 400, "invalid_input"
            )
        self.visibility("public")
        self.error(
            send(self.owner, self.packages, dict(self.package, ref="absent")),
            409,
            "visibility_changed",
        )
        self.error(self.post(self.owner, self.releases, **self.release), 409, "visibility_changed")
        self.visibility("private")
        assets = self.create_release()
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 2})
        self.visibility("public")
        self.create_release()
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 2})
        self.error(
            send(self.owner, assets, dict(self.asset, request_id=key())), 409, "visibility_changed"
        )
        self.error(
            send(self.owner, self.packages, dict(self.package, visibility="public")),
            409,
            "request_id_conflict",
        )
        self.error(
            send(self.owner, assets, dict(self.asset, request_id=self.package["request_id"])),
            409,
            "request_id_conflict",
        )

        real = sources.resolve

        def change(*args):
            self.visibility("private")
            self.visibility("public")
            return real(*args)

        with patch.object(sources, "resolve", change):
            for path in (self.packages + "/1", self.releases + "/1", self.url + "/tag?name=inner"):
                self.error(self.client.get(path), 503, "service_unavailable")
            pending = dict(self.package, request_id=key(), visibility="public", version="next")
            self.error(send(self.owner, self.packages, pending), 503, "service_unavailable")
        self.assertEqual(Package.objects.count(), 1)
        self.assertFalse(Receipt.objects.filter(request_id=pending["request_id"]).exists())
        self.assertEqual(send(self.owner, self.packages, pending).json(), {"id": 2})


class FileTests(DistributionCase):
    def test_session_csrf_retry_and_withdrawal_before_download_finishes(self):
        session = sign_in()
        self.new_issue()
        self.error(
            send(session, self.attachments, self.upload, HTTP_X_CSRFTOKEN="bad"), 403, "csrf_failed"
        )
        self.assertEqual(send(session, self.attachments, self.upload).json(), {"id": 1})
        self.assertEqual(send(self.owner, self.attachments, self.upload).json(), {"id": 1})
        verify = files.verified_content

        def withdraw(row):
            response = verify(row)
            call_command("remove_file", "1", "1", "--sha256", DIGEST, stdout=io.StringIO())
            return response

        with patch.object(files, "verified_content", withdraw):
            self.error(session.get(self.attachments + "/1/content"), 410, "file_removed")

    def test_discussion_targets_are_member_only_and_bound_to_their_root(self):
        self.new_issue()
        self.new_issue()
        self.create()
        self.request["request_id"] = key()
        self.create()
        self.post(self.owner, self.issue + "/comments", body="note", request_id=key())
        self.post(self.owner, self.detail + "/comments", **self.comment)
        thread = self.detail + "/threads"
        self.post(
            self.owner,
            thread,
            body="why",
            path="notes.txt",
            line="2",
            side="new",
            request_id=key(),
            **self.tips,
        )
        self.post(self.owner, thread + "/1/replies", body="now", request_id=key())
        git(self.bare, "branch", "-D", "fix/http")
        self.visibility("public")
        session = sign_in()
        read = issue_token(session, "read", TOKENS)
        for root, targets in (
            (self.issue, ["issue", "issue_comment"]),
            (self.detail, ["pull", "comment", "thread", "reply"]),
        ):
            url = root + "/attachments"
            other = root[:-1] + "2/attachments"
            before = self.client.get(root).json()
            for target in targets:
                upload = dict(self.upload, target=target, request_id=key())
                self.error(send(self.member, other, upload), 404, "not_found")
                self.error(send(read, url, upload), 403, "forbidden")
                response = send(self.member, url, upload)
                self.assertEqual(response.status_code, 200, response.content)
                path = f"{url}/{response.json()['id']}"
                row = read.get(path).json()
                self.assertEqual(
                    row,
                    dict(
                        EXAMPLES["attachment"],
                        id=response.json()["id"],
                        target=target,
                        target_id=1,
                        author="alex",
                        created_at=row["created_at"],
                    ),
                )
                self.content(read, path)
                self.error(self.owner.get(path.replace(url, other) + "/content"), 404, "not_found")
                self.error(self.client.get(path + "/content"), 401, "auth_required")
            self.assertEqual(self.client.get(root).json(), before)
            self.assertEqual([r["target"] for r in read.get(url).json()["items"]], targets[::-1])
            self.error(
                send(self.member, url, dict(self.upload, target="asset", request_id=key())),
                400,
                "invalid_input",
            )
        call_command("revoke", "lab/relay", "alex")
        self.error(send(self.member, url, upload), 403, "forbidden")
        for path in (url, other + "/1", url + "/1/content", self.url + "/issues/99/attachments"):
            self.error(self.client.get(path), 401, "auth_required")
            self.error(self.member.get(path), 403, "forbidden")
        self.visibility("private")
        self.error(self.member.get(url), 404, "repository_not_found")

    def test_strict_wire_format_hash_and_only_four_middleware_exceptions(self):
        self.new_issue()
        url = self.attachments
        for change in (
            dict(size=""),
            dict(size="03"),
            dict(size="0"),
            dict(size=3),
            dict(sha256=DIGEST.upper()),
            dict(target_id="0"),
            dict(extra="x"),
            dict(request_id="bad"),
            dict(target_id="01"),
            dict(filename=None),
        ):
            self.error(send(self.owner, url, dict(self.upload, **change)), 400, "invalid_input")
        for name in ("", "..", "x ", "x.", "path/file", "a\\b", "é.txt", "-opt", "a\n", "a" * 121):
            self.error(
                send(self.owner, url, dict(self.upload, filename=name)), 400, "invalid_input"
            )
        for value in (
            header(self.upload) + "=",
            "a",
            "__",
            "A" * 4097,
            header(b"\xff"),
            header(json.dumps(self.upload).encode()[:-1] + b',"size":"3"}'),
        ):
            self.error(
                self.owner.post(url, BODY, content_type=files.OCTETS, HTTP_X_UPLOAD_METADATA=value),
                400,
                "invalid_input",
            )
        for extra in (
            {"HTTP_CONTENT_ENCODING": "gzip"},
            {"CONTENT_LENGTH": "0"},
            {"CONTENT_LENGTH": ""},
            {"CONTENT_LENGTH": "x"},
        ):
            self.error(send(self.owner, url, self.upload, **extra), 400, "invalid_input")
        self.error(send(self.owner, url + "?x=1", self.upload), 400, "invalid_input")
        self.error(send(self.owner, url, dict(self.upload, size="4")), 400, "digest_mismatch")
        self.error(send(self.owner, url, self.upload, b"abd"), 400, "digest_mismatch")
        self.error(
            send(self.owner, url, dict(self.upload, size=str(files.UPLOAD_LIMIT + 1))),
            413,
            "limit_exceeded",
        )
        self.error(
            send(self.owner, url, self.upload, CONTENT_LENGTH=str(files.UPLOAD_LIMIT + 1)),
            413,
            "limit_exceeded",
        )
        self.error(self.post(self.owner, url, **self.upload), 400, "invalid_input")
        large = str(1024**2 + 1)
        for path in (
            self.url + "/issues",
            self.releases,
            url + "/",
            url + "/1/content",
            self.url + "/packages/1",
            self.url + "/pulls/01/attachments",
            self.releases + "/1/assets/1",
        ):
            self.error(
                send(self.owner, path, self.upload, CONTENT_LENGTH=large), 413, "limit_exceeded"
            )
        for path in (url, self.detail + "/attachments", self.packages, self.releases + "/1/assets"):
            self.error(
                self.owner.post(path, b"x", content_type="application/json", CONTENT_LENGTH=large),
                413,
                "limit_exceeded",
            )
            self.error(
                send(self.client, path, self.upload, CONTENT_LENGTH=large), 401, "auth_required"
            )
        self.assertFalse(StoredFile.objects.exists())
        self.assertEqual(send(self.owner, url, self.upload).json(), {"id": 1})
        different = dict(self.upload, sha256=hashlib.sha256(b"xyz").hexdigest())
        self.error(send(self.owner, url, different, b"xyz"), 409, "request_id_conflict")
        self.error(
            send(self.owner, url, dict(self.upload, filename="other")), 409, "request_id_conflict"
        )

    def test_terminated_stream_overrun_short_body_and_authorization_before_read(self):
        self.new_issue()

        class Input(io.BytesIO):
            def read(stream, n=-1):
                self.assertGreater(n, 0)
                self.assertLessEqual(n, 16 * 1024**2 + 1)
                return super().read(n)

        for body, status, code in [
            (b"x", 400, "digest_mismatch"),
            (b"x" * (16 * 1024**2 + 2), 413, "limit_exceeded"),
        ]:
            stream = Input(body)
            extra = {"wsgi.input": stream, "wsgi.input_terminated": True}
            self.error(
                send(self.client, self.attachments, self.upload, **extra), 401, "auth_required"
            )
            self.error(
                send(self.owner, self.attachments, dict(self.upload, size="0"), **extra),
                400,
                "invalid_input",
            )
            self.assertEqual(stream.tell(), 0)
            self.error(send(self.owner, self.attachments, self.upload, **extra), status, code)
            self.assertEqual(stream.tell(), min(16 * 1024**2 + 1, len(body)))

    def test_signature_metadata_quotas_and_pagination(self):
        self.new_issue()
        for body, expected in (
            (b"\x89PNG\r\n\x1a\n", "png"),
            (b"\xff\xd8\xff", "jpeg"),
            (b"\x1aE\xdf\xa3", "webm"),
            (b"0000ftyp", "mp4"),
            (b"<svg/>", "other"),
        ):
            data = dict(
                self.upload,
                size=str(len(body)),
                sha256=hashlib.sha256(body).hexdigest(),
                request_id=key(),
            )
            response = send(self.owner, self.attachments, data, body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.owner.get(self.attachments).json()["items"][0]["media"], expected)
        for _ in range(46):
            self.assertEqual(
                send(self.owner, self.attachments, dict(self.upload, request_id=key())).status_code,
                200,
            )
        first = self.owner.get(self.attachments).json()
        self.assertEqual([i["id"] for i in first["items"]], list(range(51, 1, -1)))
        self.assertEqual(first["next"], 2)
        last = self.owner.get(self.attachments + "?before=2").json()
        self.assertEqual([i["id"] for i in last["items"]], [1])
        self.assertIsNone(last["next"])
        for query in ("?before=0", "?before=2&before=2", "?next=1"):
            self.error(self.owner.get(self.attachments + query), 400, "invalid_input")
        with patch.object(files, "CONTRIBUTOR_BYTES", 3):
            self.error(send(self.owner, self.attachments, self.upload), 413, "limit_exceeded")
            self.assertEqual(send(self.member, self.attachments, self.upload).json(), {"id": 52})
            self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        with patch.object(files, "REPOSITORY_BYTES", 3):
            self.error(send(self.owner, self.attachments, self.upload), 413, "limit_exceeded")
            self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})

    def test_storage_failure_missing_or_corrupted_bytes_and_lost_response(self):
        with connection.cursor() as db:
            db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON hosting_receipt
                       BEGIN SELECT RAISE(ABORT,'storage unavailable'); END""")
            self.error(send(self.owner, self.packages, self.package), 503, "service_unavailable")
            for model in (Package, StoredFile, FileContent):
                self.assertFalse(model.objects.exists())
            self.assertFalse(Audit.objects.filter(action="Publish package").exists())
            db.execute("DROP TRIGGER reject_receipt")
            send(self.owner, self.packages, self.package)
            self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
            self.assertEqual(Package.objects.count(), 1)
            url = self.packages + "/1/content"
            self.content(self.owner, self.packages + "/1")
            db.execute("DROP TRIGGER file_content_update")
            for data in (b"bad", b"ab", b"abcd"):
                db.execute("UPDATE hosting_filecontent SET data=%s", [data])
                self.error(self.owner.get(url), 503, "service_unavailable")
            db.execute("DROP TRIGGER file_content_delete")
            db.execute("DELETE FROM hosting_filecontent")
            self.error(self.owner.get(url), 503, "service_unavailable")
            self.assertEqual(
                self.owner.get(self.packages).json()["items"][0]["file"]["sha256"], DIGEST
            )

    def test_withdrawal_preserves_history_and_releases_quota_once(self):
        self.new_issue()
        self.assertEqual(send(self.owner, self.attachments, self.upload).json(), {"id": 1})
        assets = self.create_release()
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 2})
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        for repo, file, digest in (
            ("2", "1", DIGEST),
            ("1", "4", DIGEST),
            ("1", "1", "a" * 64),
            ("1", "1", DIGEST.upper()),
        ):
            with self.assertRaises(CommandError):
                call_command("remove_file", repo, file, "--sha256", digest)
        with connection.cursor() as db:
            db.execute("""CREATE TRIGGER offline_failure BEFORE INSERT ON hosting_audit
                     BEGIN SELECT RAISE(ABORT,'storage full'); END""")
            with self.assertRaises(CommandError):
                call_command("remove_file", "1", "1", "--sha256", DIGEST)
            db.execute("DROP TRIGGER offline_failure")
        self.content(self.owner, self.attachments + "/1")
        self.assertEqual(StoredFile.objects.filter(removed_at=None).count(), 3)
        with (
            patch.object(files, "REPOSITORY_FILES", 3),
            patch.object(files, "REPOSITORY_BYTES", 9),
            patch.object(files, "CONTRIBUTOR_BYTES", 3),
        ):
            pending = dict(self.upload, request_id=key())
            self.error(send(self.owner, self.attachments, pending), 413, "limit_exceeded")
            for file_id, url in enumerate(
                (self.attachments + "/1", assets + "/2", self.packages + "/1"), 1
            ):
                for _ in range(2):
                    output = io.StringIO()
                    call_command(
                        "remove_file", "1", str(file_id), "--sha256", DIGEST, stdout=output
                    )
                    self.assertEqual(
                        output.getvalue().strip(), f"Repository 1 file {file_id} SHA-256 {DIGEST}"
                    )
                self.error(self.owner.get(url + "/content"), 410, "file_removed")
                self.error(self.client.get(url + "/content"), 401, "auth_required")
                row = self.owner.get(url).json()
                self.assertTrue(row.get("file", row)["removed_at"].endswith("Z"))
                if file_id == 1:
                    self.assertEqual(send(self.owner, self.attachments, pending).json(), {"id": 4})
        self.assertEqual(
            list(
                Audit.objects.filter(action="Withdraw file", actor=None).values_list(
                    "subject", flat=True
                )
            ),
            ["1", "2", "3"],
        )
        self.assertEqual(list(FileContent.objects.values_list("pk", flat=True)), [4])
        self.assertEqual(send(self.owner, self.attachments, self.upload).json(), {"id": 1})
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 2})
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        self.error(
            send(self.owner, assets, dict(self.asset, request_id=key())), 409, "publication_exists"
        )
        self.error(
            send(self.owner, self.packages, dict(self.package, request_id=key())),
            409,
            "publication_exists",
        )

    def test_sql_guards_scope_immutability_and_replace(self):
        self.new_issue()
        self.new_issue()
        self.post(self.owner, self.issue + "/comments", body="note", request_id=key())
        assets = self.create_release()
        self.assertEqual(send(self.owner, assets, self.asset).json(), {"id": 1})
        self.assertEqual(send(self.owner, self.packages, self.package).json(), {"id": 1})
        other = self.post(self.owner, "/api/v1/repos", name="other").json()["id"]
        for table in ("release", "storedfile", "filecontent", "package", "receipt"):
            name = "hosting_" + table
            self.blocked(f"DELETE FROM {name}")
            self.blocked(f"INSERT OR REPLACE INTO {name} SELECT * FROM {name}")
        self.blocked("UPDATE hosting_release SET ref='other'")
        self.blocked("UPDATE hosting_package SET version='other'")
        self.blocked("UPDATE hosting_filecontent SET data=x'010203'")
        self.blocked("UPDATE hosting_storedfile SET filename='new',removed_at=CURRENT_TIMESTAMP")
        self.blocked(
            """INSERT INTO hosting_package(repo_id,name,version,ref,oid,"commit",kind,file_id)
                       SELECT %s,'new',version,ref,oid,"commit",kind,1 FROM hosting_package""",
            [other],
        )
        for repo, target, issue, comment, release in (
            (other, "asset", None, None, 1),
            (1, "package", 1, None, None),
            (1, "wrong", None, None, None),
            (1, "issue_comment", 2, 1, None),
            (other, "issue", 1, None, None),
            (1, "issue", 1, 1, None),
        ):
            self.blocked(
                """INSERT INTO hosting_storedfile(repo_id,author_id,created_at,filename,size,sha256,media,target,issue_id,issue_comment_id,release_id)
                            VALUES(%s,1,CURRENT_TIMESTAMP,'new',3,%s,'other',%s,%s,%s,%s)""",
                [repo, DIGEST, target, issue, comment, release],
            )
        call_command("remove_file", "1", "1", "--sha256", DIGEST, stdout=io.StringIO())
        self.blocked("UPDATE hosting_storedfile SET removed_at=NULL WHERE id=1")
        self.blocked("UPDATE hosting_storedfile SET removed_at=CURRENT_TIMESTAMP WHERE id=1")
        self.blocked("INSERT INTO hosting_filecontent VALUES(1, x'616263')")


class CredentialTests(DistributionCase):
    def test_package_only_scopes_have_no_account_git_or_public_fallback(self):
        self.new_issue()
        session = sign_in()
        download = issue_token(session, "download")
        publish = issue_token(session, "publish")
        read = issue_token(session, "read", TOKENS)
        write = issue_token(session, "write", TOKENS)
        self.visibility("public")
        other = self.post(self.owner, "/api/v1/repos", name="other").json()
        self.post(
            self.owner,
            f"/api/v1/repos/{other['id']}/visibility",
            visibility="public",
            confirm="lab/other",
            request_id=key(),
        )
        for token in (download, publish):
            self.error(token.get("/api/v1/repos/2/packages"), 404, "repository_not_found")
            for path in (
                self.url,
                self.attachments,
                self.releases,
                self.url + "/tags",
                TOKENS,
                PACKAGE_TOKENS,
                "/api/v1/session",
                "/api/v1/repos",
                "/api/v1/explore",
                "/git/lab/relay.git/info/refs?service=git-upload-pack",
            ):
                self.error(token.get(path), 401, "invalid_credentials")
            auth = base64.b64encode(
                ("lab:" + token.defaults["HTTP_AUTHORIZATION"].split()[1]).encode()
            ).decode()
            self.error(
                self.client.get(
                    "/git/lab/relay.git/info/refs?service=git-upload-pack",
                    HTTP_AUTHORIZATION="Basic " + auth,
                ),
                401,
                "invalid_credentials",
            )
        for token in (read, write):
            self.error(self.post(token, self.releases, **self.release), 403, "forbidden")
            self.error(send(token, self.releases + "/1/assets", self.asset), 403, "forbidden")
        self.assertEqual(send(write, self.attachments, self.upload).json(), {"id": 1})
        for token in (download, read, write, self.member):
            self.error(send(token, self.packages, self.package), 403, "forbidden")
        pending = dict(self.package, visibility="public", kind="tag", ref=self.tag, oid=self.oid)
        self.assertEqual(send(publish, self.packages, pending).json(), {"id": 1})
        for token in (read, write, download, publish, self.client):
            self.assertEqual(token.get(self.packages).json()["items"][0]["file"]["id"], 2)
            self.assertEqual(token.get(self.packages + "/1").json()["source"]["commit"], self.head)
            self.assertEqual(
                token.get(self.url + "/package?name=relay&version=1.0.0").json()["id"], 1
            )
            self.content(token, self.packages + "/1")
        self.error(send(download, self.packages, pending), 403, "forbidden")
        self.assertEqual(send(self.owner, self.packages, pending).json(), {"id": 1})

    def test_password_throttle_issuance_namespace_capacity_and_revoke_by_family(self):
        session = sign_in()
        invalid = issuance("publish", password="bad", repo_id="bad")
        self.error(self.post(self.owner, PACKAGE_TOKENS, **invalid), 403, "forbidden")
        self.error(self.post(session, PACKAGE_TOKENS, **invalid), 403, "invalid_password")
        self.error(
            session.post(
                PACKAGE_TOKENS,
                data=invalid,
                content_type="application/json",
                HTTP_X_CSRFTOKEN="bad",
            ),
            403,
            "csrf_failed",
        )
        self.error(self.post(session, PACKAGE_TOKENS, **issuance("write")), 400, "invalid_input")
        request = issuance("download")
        response = self.post(session, PACKAGE_TOKENS, **request).json()
        secret = response.pop("token")
        self.assertRegex(secret, r"^pkg_[A-Za-z0-9_-]{43}$")
        self.assertEqual(
            response, dict(id=1, repo_id=1, scope="download", issuance_id=request["issuance_id"])
        )
        self.assertEqual(self.owner.get(PACKAGE_TOKENS).json(), {"items": [response], "next": None})
        self.assertEqual(
            PackageToken.objects.get().digest, hashlib.sha256(secret.encode()).hexdigest()
        )
        self.error(
            self.post(session, TOKENS, **dict(request, scope="read")), 409, "request_id_conflict"
        )
        ordinary = issuance("read")
        self.assertEqual(self.post(session, TOKENS, **ordinary).status_code, 200)
        self.error(
            self.post(session, PACKAGE_TOKENS, **dict(ordinary, scope="publish")),
            409,
            "request_id_conflict",
        )
        revoke = PACKAGE_TOKENS + "/1/revoke"
        self.error(self.post(self.owner, revoke, password=PASSWORD), 403, "forbidden")
        self.error(self.post(sign_in("alex"), revoke, password=PASSWORD), 404, "not_found")
        self.error(self.post(session, revoke, password="wrong"), 403, "invalid_password")
        self.assertEqual(self.post(session, revoke, password=PASSWORD).json(), {"ok": True})
        self.error(bearer(secret).get(self.packages), 401, "invalid_credentials")
        self.assertEqual(self.owner.get(TOKENS).status_code, 200)
        self.error(self.post(session, PACKAGE_TOKENS, **request), 409, "request_id_conflict")
        self.error(
            self.post(session, TOKENS, **dict(request, scope="read")), 409, "request_id_conflict"
        )
        for _ in range(100):
            self.assertEqual(
                self.post(session, PACKAGE_TOKENS, **issuance("download")).status_code, 200
            )
        self.error(self.post(session, PACKAGE_TOKENS, **request), 409, "request_id_conflict")
        self.error(self.post(session, PACKAGE_TOKENS, **issuance("publish")), 413, "limit_exceeded")
        self.assertEqual(self.post(session, TOKENS, **issuance()).status_code, 200)
        first = self.owner.get(PACKAGE_TOKENS).json()
        self.assertEqual(first["next"], 52)
        self.assertEqual(len(first["items"]), 50)
        self.assertEqual(self.owner.get(PACKAGE_TOKENS + "?before=52").json()["items"][0]["id"], 51)
        for _ in range(3):
            self.error(self.post(session, PACKAGE_TOKENS, **invalid), 403, "invalid_password")
        self.error(self.post(session, TOKENS, **invalid), 429, "rate_limited")

    def test_public_repo_downgrade_loss_of_membership_and_account_recovery(self):
        self.visibility("public")
        session = sign_in("alex")
        self.error(self.post(session, PACKAGE_TOKENS, **issuance("publish")), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "writer")
        publish = issue_token(session, "publish")
        pending = dict(self.package, visibility="public")
        self.assertEqual(send(publish, self.packages, pending).json(), {"id": 1})
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(send(publish, self.packages, pending), 403, "forbidden")
        self.content(publish, self.packages + "/1")
        call_command("revoke", "lab/relay", "alex")
        self.error(publish.get(self.packages), 404, "repository_not_found")
        self.error(send(publish, self.packages, pending), 404, "repository_not_found")
        self.error(self.post(session, PACKAGE_TOKENS, **issuance("download")), 403, "forbidden")
        self.assertEqual(session.get(PACKAGE_TOKENS).json()["items"][0]["id"], 1)
        self.assertEqual(
            self.post(session, PACKAGE_TOKENS + "/1/revoke", password=PASSWORD).json(), {"ok": True}
        )
        self.error(publish.get(self.packages), 401, "invalid_credentials")

        owner = sign_in()
        token = issue_token(owner, "publish")
        code = self.post(owner, RECOVERY, password=PASSWORD).json()["code"]
        self.assertEqual(
            self.post(owner, RECOVER, username="lab", code=code, password=NEW_PASSWORD).json(),
            {"ok": True},
        )
        for client in (token, self.owner):
            self.error(client.get(self.packages), 401, "invalid_credentials")
        renewed = issue_token(sign_in(password=NEW_PASSWORD), "download", password=NEW_PASSWORD)
        call_command("revoke_token", "lab")
        self.error(renewed.get(self.packages), 401, "invalid_credentials")

    def test_revalidate_grant_secret_and_visibility_after_git_and_hash(self):
        call_command("grant", "lab/relay", "alex", "writer")
        session = sign_in("alex")
        publish = issue_token(session, "publish")
        real = sources.pinned_commit

        def downgrade(*args):
            result = real(*args)
            call_command("grant", "lab/relay", "alex", "reader")
            return result

        with patch.object(sources, "pinned_commit", downgrade):
            self.error(send(publish, self.packages, self.package), 403, "forbidden")
        self.assertFalse(Package.objects.exists())
        call_command("grant", "lab/relay", "alex", "writer")

        def revoke(*args):
            result = real(*args)
            call_command("revoke_token", "alex")
            return result

        with patch.object(sources, "pinned_commit", revoke):
            self.error(send(publish, self.packages, self.package), 401, "invalid_credentials")
        self.assertFalse(Package.objects.exists())
        publish = issue_token(session, "publish")
        self.assertEqual(send(publish, self.packages, self.package).json(), {"id": 1})
        path = self.packages + "/1/content"
        verify = files.verified_content

        def after_hash(row):
            result = verify(row)
            call_command("revoke_token", "alex")
            return result

        with patch.object(files, "verified_content", after_hash):
            self.error(publish.get(path), 401, "invalid_credentials")
        self.visibility("public")

        def hide(row):
            result = verify(row)
            self.visibility("private")
            return result

        with patch.object(files, "verified_content", hide):
            self.error(self.client.get(path), 401, "auth_required")

        def interval(row):
            result = verify(row)
            self.visibility("public")
            self.visibility("private")
            return result

        with patch.object(files, "verified_content", interval):
            self.error(self.owner.get(path), 503, "service_unavailable")
