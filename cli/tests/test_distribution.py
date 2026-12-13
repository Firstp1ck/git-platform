import base64
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

from test_gp import CLI, FIXTURES, PR, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "distribution.json").read_text())
REPO = REPOS + "/7"
ATTACHMENTS = PR + "/attachments"
ISSUE = REPO + "/issues/1/attachments"
RELEASES = REPO + "/releases"
ASSETS = RELEASES + "/8/assets"
PACKAGES = REPO + "/packages"
CREDENTIAL = EXAMPLES["created_package_token"]["token"]
SHA = EXAMPLES["asset"]["sha256"]
OID = EXAMPLES["tag"]["oid"]
TAG = ["7", "build/v1"]
TREE = ["tag", "tree", *TAG, "--oid", OID]
BLOB = ["tag", "blob", *TAG, "--oid", OID, "--path", "notes.txt"]
RELEASE = ["release", "publish", *TAG, "--oid", OID, "--title", "First build"]
PUBLISH = ["package", "publish", "7", "relay", "1.0.0"]
SOURCE = ["--kind", "branch", "--ref", "fix/http", "--oid", "7" * 40]
PRIVATE = ["--visibility", "private"]
PUBLIC = ["--visibility", "public"]
PULL = ["7", "pull", "42"]
ADD = ["attachment", "add", *PULL]
UPLOAD = ["release", "upload", "7", "8"]
ASSET = ["release", "download", "7", "8", "52"]
PACKAGE = ["package", "download", "7", "9"]
RESOLVE = ["package", "resolve", "7", "relay", "1.0.0"]
TOKENS = ["auth", "package-tokens"]
LIMIT = 16 * 1024 * 1024


class DistributionTests(LoopbackCase):
    def test_public_reads_match_shared_examples(self):
        pin = {"name": ["build/v1"], "oid": [OID]}
        for args, path, query, key, label in (
            (["tag", "list", "7"], "/tags", {}, "tags", "blob target"),
            (["tag", "show", *TAG], "/tag", {"name": ["build/v1"]}, "tag", "release 8"),
            (TREE, "/tag/tree", dict(pin, path=[""]), "tree", "blob  notes.txt"),
            (BLOB, "/tag/blob", dict(pin, path=["notes.txt"]), "blob", "first\nafter"),
            (["release", "list", "7"], "/releases", {}, "releases", "First build"),
            (
                ["release", "show", "7", "8"],
                "/releases/8",
                {},
                "release",
                "Includes the retry fix.",
            ),
            (["release", "assets", "7", "8"], "/releases/8/assets", {}, "assets", SHA),
            (["package", "list", "7"], "/packages", {}, "packages", "relay 1.0.0"),
            (["package", "show", "7", "9"], "/packages/9", {}, "package", "source moved"),
            (RESOLVE, "/package", {"name": ["relay"], "version": ["1.0.0"]}, "package", "file 53"),
        ):
            for guest in (True, False):
                with self.subTest(args=args, guest=guest):
                    cmd = ["--anonymous", *args] if guest else args
                    reply = EXAMPLES[key]
                    result = self.invoke(cmd, reply, machine=guest)
                    if guest:
                        self.assertEqual(json.loads(result.stdout), reply)
                    else:
                        self.assertIn(label, result.stdout)
                    method, url, params, headers, body = self.server.calls[0]
                    self.assertEqual((method, url, params, body), ("GET", REPO + path, query, None))
                    self.assertEqual(
                        headers.get("Authorization"), None if guest else "Bearer " + TOKEN
                    )
                    self.assertEqual(result.stderr, "")

    def test_paging_members_and_credentials(self):
        for args, path, key, label in (
            (["attachment", "list", *PULL], ATTACHMENTS, "attachments", "reply 9"),
            (
                ["attachment", "list", "7", "issue", "1"],
                ISSUE,
                "issue_attachments",
                "issue_comment 1",
            ),
            (TOKENS, "/api/v1/account/package-tokens", "package_tokens", "download  repo 7"),
            (["--anonymous", "release", "assets", "7", "8"], ASSETS, "assets", "file 52"),
            (["--anonymous", "release", "list", "7"], RELEASES, "releases", "First build"),
            (["--anonymous", "package", "list", "7"], PACKAGES, "packages", SHA),
        ):
            with self.subTest(args=args):
                page = EXAMPLES[key]
                cursor = page["items"][-1]["id"]
                reply = dict(page, next=cursor)
                result = self.invoke([*args, "--before", "80"], reply)
                self.assertIn(label, result.stdout)
                self.assertIn("gp " + " ".join(args) + f" --before {cursor}", result.stdout)
                self.assertEqual(self.server.calls[0][:3], ("GET", path, {"before": ["80"]}))
                self.assertEqual(json.loads(self.invoke(args, page, machine=True).stdout), page)
                self.invoke([*args, "--before", str(cursor)], page, exit_code=3)
                if "--anonymous" not in args:
                    self.invoke(["--anonymous", *args], calls=0, exit_code=2)

    def test_malformed_metadata_is_never_printed(self):
        tag = EXAMPLES["tag"]
        package = EXAMPLES["package"]
        token = EXAMPLES["created_package_token"]
        for args, bad in (
            (["tag", "show", *TAG], dict(tag, name="different")),
            (["tag", "show", *TAG], dict(tag, target_kind="tree")),
            (["tag", "list", "7"], dict(items=[tag, tag])),
            (TREE, dict(EXAMPLES["tree"], oid="not an oid")),
            (BLOB, dict(EXAMPLES["blob"], text=None)),
            (["release", "show", "7", "8"], dict(EXAMPLES["release"], id=True)),
            (["release", "show", "7", "8"], dict(EXAMPLES["release"], source_state="unknown")),
            (["release", "assets", "7", "8"], EXAMPLES["attachments"]),
            (["attachment", "list", *PULL], EXAMPLES["issue_attachments"]),
            (
                ["attachment", "list", *PULL],
                {"items": [dict(EXAMPLES["attachment"], target="pull")], "next": None},
            ),
            (RESOLVE, dict(package, version="2")),
            (RESOLVE, dict(package, file=dict(package["file"], sha256=SHA.upper()))),
            (RESOLVE, dict(package, file=None)),
            (TOKENS, dict(items=[token], next=None)),
            (
                TOKENS,
                dict(items=[dict(EXAMPLES["package_tokens"]["items"][0], scope="read")], next=None),
            ),
            (["auth", "tokens"], EXAMPLES["package_tokens"]),
        ):
            with self.subTest(args=args, bad=bad):
                result = self.invoke(args, bad, machine=True, exit_code=3)
                self.assertNotIn(CREDENTIAL, result.stderr)
                self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")

    def test_exact_lookup_and_safe_human_text(self):
        name = "é/one&two+#%"
        tag = dict(EXAMPLES["tag"], name=name)
        self.invoke(["tag", "show", "7", name], tag)
        self.assertEqual(self.server.calls[0][2], {"name": [name]})
        error = self.invoke(
            ["--anonymous", "tag", "list", "7"], EXAMPLES["limit_exceeded"], status=413, exit_code=1
        )
        self.assertIn("gp --anonymous tag show 7 NAME", error.stderr)
        missing = dict(EXAMPLES["missing_source"], notes="a\x1b[2J\nlast\r", title="title\nspoof")
        out = self.invoke(["release", "show", "7", "8"], missing).stdout
        self.assertIn("source missing", out)
        self.assertIn("7" * 40, out)
        self.assertIn(r"title\nspoof", out)
        self.assertIn(r"a\x1b[2J", out)
        self.assertNotIn("\x1b", out)
        for key in ("revision_changed", "source_unavailable"):
            self.invoke(BLOB, EXAMPLES[key], status=409, exit_code=1)
        self.assertIn("No tags", self.invoke(["tag", "list", "7"], dict(items=[])).stdout)

    def test_release_pins_audience_tag_and_receipt(self):
        receipt = EXAMPLES["release_receipt"]
        for visibility, notes in (("private", ""), ("public", "notes\nline 2")):
            args = [*RELEASE, "--visibility", visibility]
            if notes:
                args += ["--notes", notes]
            result = self.invoke(args, receipt, machine=True)
            notice = json.loads(result.stderr)
            self.assertIn(visibility, notice["warning"])
            self.assertEqual(json.loads(result.stdout), receipt)
            key = notice["request_id"]
            self.assertEqual(uuid.UUID(key).version, 4)
            method, path, query, headers, body = self.server.calls[0]
            self.assertEqual((method, path, query), ("POST", RELEASES, {}))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(
                body,
                dict(
                    tag="build/v1",
                    title="First build",
                    oid=OID,
                    visibility=visibility,
                    notes=notes,
                    request_id=key,
                ),
            )
            retry = [*args, "--request-id", key]
            self.assertIn("Release ID: 8", self.invoke(retry, receipt).stdout)
            self.assertEqual(self.server.calls[0][-1], body)
            lost = self.invoke(retry, status=None, exit_code=3)
            self.assertIn("--request-id " + key, lost.stderr)
            self.assertNotIn("--sha256", lost.stderr)
            stale = self.invoke(args, EXAMPLES["visibility_changed"], status=409, exit_code=1)
            self.assertIn("new request ID", stale.stderr)
            self.assertNotIn("Outcome unknown", stale.stderr)

    def test_dedicated_credential_never_goes_to_unrelated_routes(self):
        legacy = "pkg_" + "x" * 39
        self.invoke(["tag", "list", "7"], EXAMPLES["tags"], GIT_PLATFORM_TOKEN=legacy)
        self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + legacy)
        for args in (TOKENS, ["tag", "list", "7"], ["repo", "show", "7"], [*RELEASE, *PUBLIC]):
            self.invoke(args, exit_code=2, GIT_PLATFORM_TOKEN=CREDENTIAL)
        self.invoke(
            ["--anonymous", "tag", "list", "7"], EXAMPLES["tags"], GIT_PLATFORM_TOKEN=CREDENTIAL
        )
        self.assertNotIn("Authorization", self.server.calls[0][3])
        for status, code in (
            (401, "invalid_credentials"),
            (403, "forbidden"),
            (404, "repository_not_found"),
        ):
            for machine in (True, False):
                error = dict(code=code, detail="Denied " + CREDENTIAL)
                result = self.invoke(
                    RESOLVE,
                    error,
                    status=status,
                    exit_code=1,
                    machine=machine,
                    GIT_PLATFORM_TOKEN=CREDENTIAL,
                )
                self.assertIn("scope", result.stderr)
                self.assertIn("membership", result.stderr)
                self.assertNotIn("gp repo show", result.stderr)
                self.assertNotIn(CREDENTIAL, result.stderr)

    def test_reject_bad_arguments_before_contacting_host(self):
        for args in (
            RELEASE,
            [*RELEASE, *PUBLIC, "--notes", "x" * 16001],
            [*RELEASE, *PRIVATE, *PUBLIC],
            [*TREE, "--oid", OID],
            ["tag", "show", "7", "a" * 1025],
            ["tag", "show", "7", "main~2"],
            ["tag", "tree", *TAG, "--oid", OID.upper()],
            [*TREE, "--path", "../file"],
            ["tag", "blob", *TAG, "--oid", OID],
            [*RESOLVE[:-1], "1.0+alpha"],
            [*ADD, "file", "--target", "comment"],
            [*ADD, "file", "--target-id", "1"],
            [*ADD, "file", "--target", "issue", "--target-id", "42"],
            [*ADD, "file", "--target", "pull", "--target-id", "1"],
            [*UPLOAD, "file"],
            [*PUBLISH, "file", *SOURCE],
            ASSET,
            PACKAGE,
            ["--anonymous", *RELEASE, *PUBLIC],
            ["--anonymous", *ADD, "file"],
            ["--anonymous", *PUBLISH, "file", *SOURCE, *PRIVATE],
        ):
            with self.subTest(args=args):
                result = self.invoke(args, machine=True, exit_code=2)
                self.assertEqual(json.loads(result.stderr)["code"], "usage")


def content(body=b"abc", *, override=None, omit=(), before=None, extra=()):
    def serve(handler, status):
        if before:
            before()
        handler.send_response(status)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": "3",
            "X-Content-SHA256": SHA,
            "Content-Disposition": 'attachment; filename="build.bin"',
            **(override or {}),
        }
        for key, value in (*headers.items(), *extra):
            if key not in omit:
                handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(body)

    return serve


class TransferTests(LoopbackCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.source = self.folder / "build.bin"
        self.source.write_bytes(b"abc")
        self.output = self.folder / "chosen"
        self.asset = [*ASSET, "--output", self.output]

    def uploads(self):
        return (
            ([*ADD, self.source], ATTACHMENTS, "attachment", dict(target="pull", target_id="42")),
            (
                ["attachment", "add", "7", "issue", "1", self.source],
                ISSUE,
                "attachment",
                dict(target="issue", target_id="1"),
            ),
            ([*UPLOAD, self.source, *PUBLIC], ASSETS, "asset", dict(visibility="public")),
            (
                [*PUBLISH, self.source, *SOURCE, *PRIVATE],
                PACKAGES,
                "package",
                dict(EXAMPLES["package_upload"], request_id=None),
            ),
        )

    def upload_fields(self, path, data=b"abc", credential=TOKEN):
        method, url, query, headers, body = self.server.calls[0]
        self.assertEqual((method, url, query), ("POST", path, {}))
        self.assertEqual(headers["Authorization"], "Bearer " + credential)
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Content-Length"], str(len(data)))
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(body, data)
        encoded = headers["X-Upload-Metadata"]
        self.assertLessEqual(len(encoded), 4096)
        self.assertRegex(encoded, "^[a-zA-Z0-9_-]+$")
        return json.loads(base64.urlsafe_b64decode(encoded + "==="))

    def test_octet_stream_fields_and_receipts(self):
        for args, path, key, extra in self.uploads():
            with self.subTest(key=key, path=path):
                credential = CREDENTIAL if key == "package" else TOKEN
                receipt = EXAMPLES[key + "_receipt"]
                result = self.invoke(args, receipt, machine=True, GIT_PLATFORM_TOKEN=credential)
                self.assertEqual(json.loads(result.stdout), receipt)
                notice = json.loads(result.stderr)
                self.assertEqual(notice["sha256"], SHA)
                self.assertEqual(notice["filename"], "build.bin")
                self.assertEqual(uuid.UUID(notice["request_id"]).version, 4)
                self.assertIn(extra.get("visibility", "members"), notice["warning"])
                expected = dict(
                    extra,
                    filename="build.bin",
                    size="3",
                    sha256=SHA,
                    request_id=notice["request_id"],
                )
                self.assertEqual(self.upload_fields(path, credential=credential), expected)

    def test_saved_targets_and_renamed_file(self):
        for kind, target in (
            ("issue", "issue_comment"),
            ("pull", "comment"),
            ("pull", "thread"),
            ("pull", "reply"),
        ):
            number, url = ("1", ISSUE) if kind == "issue" else ("42", ATTACHMENTS)
            args = [
                "attachment",
                "add",
                "7",
                kind,
                number,
                self.source,
                "--target",
                target,
                "--target-id",
                "9",
                "--filename",
                "Case 2.png",
            ]
            out = self.invoke(args, EXAMPLES["attachment_receipt"])
            self.assertIn("Case 2.png", out.stderr)
            self.assertIn(SHA, out.stderr)
            fields = self.upload_fields(url)
            self.assertEqual(
                fields,
                dict(
                    EXAMPLES["upload"],
                    filename="Case 2.png",
                    target=target,
                    request_id=fields["request_id"],
                ),
            )
            self.assertIn(fields["request_id"], out.stderr)

    def test_lost_acknowledgement_cannot_send_changed_bytes(self):
        for args, path, key, _ in self.uploads():
            with self.subTest(key=key):
                self.source.write_bytes(b"abc")
                lost = self.invoke(args, status=None, machine=True, exit_code=3)
                notice, error = map(json.loads, lost.stderr.splitlines())
                original = self.upload_fields(path)
                request_id = notice["request_id"]
                self.assertEqual(error["request_id"], request_id)
                self.assertEqual(error["code"], "transport_error")
                self.assertIn("--request-id " + request_id, error["detail"])
                self.assertIn("--sha256 " + SHA, error["detail"])
                retry = [*args, "--request-id", request_id]
                self.invoke(retry, exit_code=2)
                retry.extend(["--sha256", SHA])
                self.source.write_bytes(b"abd")
                result = self.invoke(retry, exit_code=2, machine=True)
                self.assertIn("--sha256", json.loads(result.stderr)["detail"])
                self.source.write_bytes(b"abc")
                self.invoke(retry, EXAMPLES[key + "_receipt"])
                self.assertEqual(self.upload_fields(path), original)

    def test_ambiguous_and_definite_upload_errors(self):
        args = [*UPLOAD, self.source, *PRIVATE]
        for status, data, exit_code in (
            (200, {"id": True}, 3),
            (201, {"id": 52}, 3),
            (408, b"bad", 1),
            (307, b"", 1),
            (503, dict(code="service_unavailable", detail="Unavailable."), 1),
        ):
            result = self.invoke(args, data, status=status, exit_code=exit_code)
            self.assertIn("--sha256 " + SHA, result.stderr)
            self.assertIn("--request-id " + self.upload_fields(ASSETS)["request_id"], result.stderr)
        conflict = self.invoke(args, EXAMPLES["publication_exists"], status=409, exit_code=1)
        self.assertIn("reserved", conflict.stderr)
        self.assertIn("withdrawal", conflict.stderr)
        self.assertNotIn("Outcome unknown", conflict.stderr)
        bad = self.invoke(args, EXAMPLES["digest_mismatch"], status=400, exit_code=1)
        self.assertNotIn("Outcome unknown", bad.stderr)

    def test_utf8_header_and_16_mib_boundary_on_every_endpoint(self):
        data = b"x" * LIMIT
        self.source.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        for args, path, key, _ in self.uploads():
            with self.subTest(path=path):
                self.invoke([*args, "--sha256", digest], EXAMPLES[key + "_receipt"])
                fields = self.upload_fields(path, data)
                self.assertEqual(fields["size"], str(LIMIT))
                self.assertEqual(fields["sha256"], digest)
        self.source.write_bytes(b"abc")
        ref = "雪" * 341 + "x"
        args = [*PUBLISH, self.source, *PRIVATE, "--kind", "tag", "--ref", ref, "--oid", OID]
        self.invoke(args, EXAMPLES["package_receipt"])
        self.assertEqual(self.upload_fields(PACKAGES)["ref"], ref)
        header = self.server.calls[0][3]["X-Upload-Metadata"]
        self.assertIn(ref.encode(), base64.urlsafe_b64decode(header + "==="))

    def test_reject_unsafe_paths_sizes_and_names_without_upload(self):
        alias = self.folder / "alias"
        alias.symlink_to(self.source)
        subdir = self.folder / "subdir"
        subdir.symlink_to(self.folder)
        fifo = self.folder / "fifo"
        os.mkfifo(fifo)
        for path in (
            self.folder,
            alias,
            fifo,
            subdir / "build.bin",
            self.folder / "absent",
            "/dev/null",
        ):
            with self.subTest(path=path):
                self.invoke([*ADD, path, "--filename", "file"], exit_code=2)
        for value in ("", ".env", "../out", "try. ", "try.", "x\n", "x" * 121, "雪.txt"):
            self.invoke([*ADD, self.source, "--filename", value], exit_code=2)
        self.invoke([*ADD, self.source, "--sha256", SHA.upper()], exit_code=2)
        for size in (0, LIMIT + 1):
            with self.source.open("wb") as output:
                output.truncate(size)
            for args, *_ in self.uploads():
                self.invoke(args, exit_code=2)

    def test_private_build_download(self):
        artifact = dict(
            EXAMPLES["asset"],
            step="test",
            audience="members",
            media="other",
            expires_at="2027-01-01T00:00:00Z",
        )
        cmd = ["run", "artifacts", "7", "51"]
        result = self.invoke(cmd, {"items": [artifact]})
        self.assertIn(artifact["sha256"], result.stdout)
        output = self.folder / "result"
        download = ["run", "download", "7", "51", "52", "--output", output]
        self.invoke(download, dict(artifact, id=1), exit_code=3)
        self.assertFalse(output.exists())
        self.invoke(download, artifact, calls=2, followups=[(200, content())])
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), artifact["sha256"])

    def test_download_verifies_content_and_prints_only_file_metadata(self):
        for i, (args, key, path, credential) in enumerate(
            (
                (["attachment", "download", *PULL, "51"], "attachment", ATTACHMENTS + "/51", TOKEN),
                (
                    ["attachment", "download", "7", "issue", "1", "49"],
                    "issue",
                    ISSUE + "/49",
                    TOKEN,
                ),
                (ASSET, "asset", ASSETS + "/52", TOKEN),
                (["--anonymous", *ASSET], "asset", ASSETS + "/52", None),
                (PACKAGE, "package", PACKAGES + "/9", CREDENTIAL),
                (["--anonymous", *PACKAGE], "package", PACKAGES + "/9", None),
            )
        ):
            with self.subTest(path=path, credential=credential):
                metadata = (
                    EXAMPLES["issue_attachments"]["items"][0] if key == "issue" else EXAMPLES[key]
                )
                output = self.folder / f"output-{i}"
                result = self.invoke(
                    [*args, "--output", output],
                    metadata,
                    calls=2,
                    followups=[(200, content())],
                    machine=True,
                    GIT_PLATFORM_TOKEN=credential or CREDENTIAL,
                )
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), metadata.get("file", metadata))
                self.assertEqual(output.read_bytes(), b"abc")
                self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
                for call, url in zip(self.server.calls, [path, path + "/content"], strict=True):
                    self.assertEqual(call[:3], ("GET", url, {}))
                    self.assertEqual(
                        call[3].get("Authorization"), "Bearer " + credential if credential else None
                    )
        result = self.invoke(self.asset, EXAMPLES["asset"], calls=2, followups=[(200, content())])
        self.assertIn(SHA, result.stdout)
        self.assertIn(str(self.output), result.stdout)
        self.assertIn("file 52", result.stdout)

    def test_maximum_download_and_bad_metadata(self):
        asset = EXAMPLES["asset"]
        for invalid in (
            dict(id=51),
            dict(size=0),
            dict(size=LIMIT + 1),
            dict(filename="../file"),
            dict(removed_at=False),
            dict(sha256="0" * 63),
        ):
            self.invoke(self.asset, dict(asset, **invalid), exit_code=3)
        self.invoke(
            [*PACKAGE, "--output", self.output], dict(EXAMPLES["package"], id=53), exit_code=3
        )
        self.assertFalse(self.output.exists())
        data = b"x" * LIMIT
        digest = hashlib.sha256(data).hexdigest()
        body = content(data, override={"X-Content-SHA256": digest, "Content-Length": str(LIMIT)})
        self.invoke(
            self.asset, dict(asset, size=LIMIT, sha256=digest), calls=2, followups=[(200, body)]
        )
        self.assertEqual(self.output.read_bytes(), data)

    def test_corrupt_or_unframed_bytes_never_leave_partial_files(self):
        for response in (
            content(b"bad"),
            content(b"ab"),
            content(omit=["Content-Length"]),
            content(omit=["X-Content-SHA256"]),
            content(omit=["Content-Type"]),
            content(override={"Content-Type": "text/html"}),
            content(override={"Content-Encoding": "gzip"}),
            content(override={"Transfer-Encoding": "chunked"}),
            content(override={"Content-Length": str(LIMIT + 1)}),
            content(override={"Content-Length": "2"}),
            content(override={"X-Content-SHA256": "0" * 64}),
            content(extra=[("Content-Length", "3")]),
            content(extra=[("X-Content-SHA256", SHA)]),
        ):
            result = self.invoke(
                self.asset,
                EXAMPLES["asset"],
                followups=[(200, response)],
                calls=2,
                machine=True,
                exit_code=3,
            )
            self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")
            self.assertEqual(list(self.folder.iterdir()), [self.source])

    def test_redirect_denial_and_withdrawal_do_not_save_bytes(self):
        removed = EXAMPLES["withdrawn_asset"]
        page = dict(items=[removed], next=None)
        out = self.invoke(["release", "assets", "7", "8"], page).stdout
        self.assertIn("Withdrawn", out)
        self.assertIn(SHA, out)
        self.assertIn("file 52", out)
        already = self.invoke(self.asset, removed, machine=True, exit_code=1)
        self.assertEqual(json.loads(already.stderr)["code"], "file_removed")
        self.assertIn(SHA, already.stderr)
        self.assertIn("52", already.stderr)
        self.invoke(self.asset, status=307, exit_code=1)
        for status, error, code in (
            (302, {}, "redirect"),
            (410, EXAMPLES["file_removed"], "file_removed"),
            (403, dict(code="forbidden", detail="Lost access."), "forbidden"),
            (
                503,
                dict(code="service_unavailable", detail="Damaged storage."),
                "service_unavailable",
            ),
        ):
            result = self.invoke(
                self.asset,
                EXAMPLES["asset"],
                followups=[(status, error)],
                calls=2,
                machine=True,
                exit_code=1,
            )
            failure = json.loads(result.stderr)
            self.assertEqual(failure["code"], code)
            if status == 410:
                self.assertIn(SHA, failure["detail"])
                self.assertIn("previous downloads", failure["detail"])
            self.assertEqual(list(self.folder.iterdir()), [self.source])

    def test_explicit_destination_and_competing_writer(self):
        dangling = self.folder / "dangling"
        dangling.symlink_to(self.output)
        alias = self.folder / "alias"
        alias.symlink_to(self.folder)
        for path in (
            "-",
            "",
            self.source,
            self.folder,
            dangling,
            alias / "out",
            self.folder / "absent" / "out",
        ):
            self.invoke([*ASSET, "--output", path], exit_code=2)
        self.assertEqual(self.source.read_bytes(), b"abc")
        self.assertFalse(self.output.exists())
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                target = self.folder / ("link" if symlink else "winner")

                def race(path=target, link=symlink):
                    if link:
                        path.symlink_to(self.source)
                    else:
                        path.write_bytes(b"winner")

                failed = self.invoke(
                    [*ASSET, "--output", target],
                    EXAMPLES["asset"],
                    followups=[(200, content(before=race))],
                    calls=2,
                    machine=True,
                    exit_code=3,
                )
                self.assertEqual(json.loads(failed.stderr)["code"], "file_error")
                self.assertEqual(target.is_symlink(), symlink)
                self.assertEqual(target.read_bytes(), b"abc" if symlink else b"winner")
                self.assertEqual(list(self.folder.glob(".gp-*")), [])

    def test_interrupt_or_deadline_during_content_get(self):
        for interrupt, expected in ((signal.SIGINT, 130), (signal.SIGALRM, 3)):
            started = threading.Event()
            finish = threading.Event()

            def wait_for_signal(handler, status, ready=started, done=finish):
                ready.set()
                done.wait(timeout=5)

            self.server.calls = []
            self.server.status = 200
            self.server.body = json.dumps(EXAMPLES["asset"]).encode()
            self.server.preview = None
            self.server.missing = 0
            self.server.followups = [(200, wait_for_signal)]
            with subprocess.Popen(
                [sys.executable, "-B", CLI, "--json", *self.asset],
                env=dict(self.environment, GIT_PLATFORM_TOKEN=TOKEN),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as proc:
                try:
                    self.assertTrue(started.wait(timeout=3))
                    proc.send_signal(interrupt)
                    stdout, stderr = proc.communicate(timeout=3)
                finally:
                    finish.set()
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, expected)
                self.assertEqual(stdout, "")
                self.assertEqual(json.loads(stderr)["code"], "transport_error")
                self.assertEqual(list(self.folder.iterdir()), [self.source])
