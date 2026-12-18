import copy
import hashlib
import json
import tempfile
from pathlib import Path

from test_distribution import content
from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

LIST = ["actions", "artifact", "list", "7", "51"]
DOWNLOAD = ["actions", "artifact", "download", "7", "51"]
ROUTE = REPOS + "/7/actions/runs/51/artifacts"
ARTIFACTS = json.loads((FIXTURES / "actions.json").read_text())["artifacts"]


class ActionsArtifacts(LoopbackCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / "chosen"
        self.download = [*DOWNLOAD, "82", "--output", str(self.output)]

    def test_list(self):
        result = self.invoke(LIST, ARTIFACTS)
        self.assertEqual(self.server.calls[0][1:3], (ROUTE, {}))
        self.assertIn("dist+linux", result.stdout)
        self.assertEqual(json.loads(self.invoke(LIST, ARTIFACTS, machine=True).stdout), ARTIFACTS)

    def test_download(self):
        result = self.invoke(
            self.download, ARTIFACTS, followups=[(200, content())], calls=2, machine=True
        )
        self.assertEqual(json.loads(result.stdout), ARTIFACTS["items"][2])
        self.assertEqual(self.output.read_bytes(), b"abc")
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.directory.iterdir()), [self.output])
        self.assert_reads(ROUTE, ROUTE + "/82/content")

    def assert_reads(self, *paths):
        self.assertEqual([call[1] for call in self.server.calls], list(paths))
        for method, _, query, headers, body in self.server.calls:
            self.assertEqual((method, query, body), ("GET", {}, None))
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertNotIn("X-Request-ID", headers)

    def test_terminal_order_and_escaping(self):
        data = copy.deepcopy(ARTIFACTS)
        data["items"][2].update(name="rélease+\u202e\u009b.Z", job="build\x1b[2J")
        result = self.invoke(LIST, data)
        self.assert_reads(ROUTE)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 8)
        self.assertTrue(all(line.isprintable() for line in lines))
        self.assertIn("Artifact 84  log  attempt 2  job probe (succeeded)", lines[0])
        self.assertIn("Artifact 83  log  attempt 1  job probe (failed)", lines[2])
        self.assertIn(r"rélease+\u202e\x9b.Z", lines[4])
        self.assertIn(r"build\x1b[2J", lines[4])
        for i, row in enumerate(data["items"]):
            self.assertIn(f"{row['size']} bytes", lines[i * 2])
            line = lines[i * 2 + 1]
            self.assertIn(row["sha256"], line)
            self.assertIn(row["expires_at"], line)
            self.assertIn("promotable yes" if row["promotable"] else "promotable no", line)
        self.assertIn("No artifacts", self.invoke(LIST, {"items": []}).stdout)

    def test_refuse_whole_list_before_printing_or_downloading(self):
        rows = ARTIFACTS["items"]
        malformed = [
            {},
            {"items": None},
            {"items": rows, "next": None},
            {"items": [rows[1], rows[0]]},
            {"items": [rows[3], rows[2]]},
            {"items": [dict(rows[0], id=81), *rows[1:]]},
            {"items": [*rows, None]},
            {"items": [*rows, {}]},
        ]
        for change in (
            {"id": True},
            {"id": 84},
            {"id": 0},
            {"attempt_number": False},
            {"name": "x/y"},
            {"name": " x"},
            {"name": "x" * 121},
            {"name": "dist+linux"},
            {"name": "x\x7f"},
            {"size": True},
            {"size": 0},
            {"size": -1},
            {"size": 8 * 1024**2 + 1},
            {"size": 1.0},
            {"sha256": "A" * 64},
            {"job": ""},
            {"job_status": "success"},
            {"expires_at": "2026-13-01T00:00:00Z"},
            {"expired": 0},
            {"promotable": 1},
            {"expired": True},
            {"job_status": "failed"},
            {"url": "elsewhere"},
        ):
            malformed.append({"items": [*rows[:-1], dict(rows[-1], **change)]})
        for index, data in enumerate(malformed):
            with self.subTest(index=index):
                result = self.invoke(
                    self.download if index % 2 else LIST, data, machine=True, exit_code=3
                )
                self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")
                self.assert_reads(ROUTE)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_no_substitution_or_content_read_for_missing_or_expired_id(self):
        for code in ("not_found", "artifact_expired"):
            data = copy.deepcopy(ARTIFACTS)
            if code == "not_found":
                data["items"].pop(1)
            else:
                data["items"][1]["expired"] = True
            result = self.invoke(
                [*DOWNLOAD, "83", "--output", str(self.output)], data, exit_code=1, machine=True
            )
            self.assertEqual(json.loads(result.stderr)["code"], code)
            self.assert_reads(ROUTE)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_content_endpoint_decides_even_when_job_failed(self):
        args = [*DOWNLOAD, "83", "--output", str(self.output)]
        for status, code, hint in (
            (403, "forbidden", "membership"),
            (404, "not_found", "Older servers"),
            (404, None, "Older servers"),
            (409, "artifact_not_downloadable", "artifact list"),
            (410, "artifact_expired", "artifact list"),
            (503, "unavailable", "storage"),
            (302, "redirect", "redirect"),
        ):
            with self.subTest(status=status, code=code):
                error = {"code": code, "detail": "Unavailable."} if code else None
                result = self.invoke(
                    args, ARTIFACTS, followups=[(status, error)], calls=2, exit_code=1
                )
                self.assertIn(hint, result.stderr)
                self.assert_reads(ROUTE, ROUTE + "/83/content")
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_old_server_or_lost_access_before_listing(self):
        for status in (403, 404):
            result = self.invoke(self.download, status=status, exit_code=1)
            self.assertIn("membership" if status == 403 else "Older servers", result.stderr)
            self.assert_reads(ROUTE)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_corruption_and_untrusted_headers(self):
        for serve in (
            content(b"xbc"),
            content(b"a"),
            content(omit=("X-Content-SHA256",)),
            content(override={"Content-Length": "2"}),
            content(override={"Content-Type": "text/plain"}),
            content(extra=[("Content-Length", "3")]),
            content(override={"Content-Encoding": "gzip"}),
            content(b"xyz", override={"X-Content-SHA256": hashlib.sha256(b"xyz").hexdigest()}),
        ):
            result = self.invoke(
                self.download, ARTIFACTS, followups=[(200, serve)], calls=2, exit_code=3
            )
            self.assertIn("verification", result.stderr)
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_one_byte_and_archive_bytes_are_saved_verbatim(self):
        for i, body in enumerate((b"x", b"PK\x05\x06" + bytes(18))):
            data = copy.deepcopy(ARTIFACTS)
            digest = hashlib.sha256(body).hexdigest()
            data["items"][2].update(size=len(body), sha256=digest)
            serve = content(
                body, override={"Content-Length": str(len(body)), "X-Content-SHA256": digest}
            )
            path = self.directory / f"out{i}"
            result = self.invoke(
                [*self.download[:-1], str(path)], data, followups=[(200, serve)], calls=2
            )
            self.assertIn("Artifact 82", result.stdout)
            self.assertEqual(path.read_bytes(), body)

    def test_destination_conflicts_and_invalid_arguments(self):
        for args in (
            DOWNLOAD + ["82"],
            [*self.download[:-1], "-"],
            [*self.download, "--request-id", "x"],
            [*DOWNLOAD, "01", "--output", str(self.output)],
            ["--anonymous", *LIST],
        ):
            self.invoke(args, exit_code=2)
        for prefix in ("run_", "pkg_"):
            self.invoke(self.download, exit_code=2, GIT_PLATFORM_TOKEN=prefix + "a" * 43)
        self.assertEqual(list(self.directory.iterdir()), [])
        race = content(before=lambda: self.output.write_bytes(b"mine"))
        self.invoke(self.download, ARTIFACTS, followups=[(200, race)], calls=2, exit_code=3)
        self.invoke(self.download, exit_code=2)
        self.assertEqual(self.output.read_bytes(), b"mine")
        self.assertEqual(list(self.directory.iterdir()), [self.output])

    def test_named_account_verification_precedes_listing(self):
        identity = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
        env = {
            "HOME": self.enterContext(tempfile.TemporaryDirectory()),
            "GIT_PLATFORM_TOKEN_WORK": TOKEN,
        }
        self.invoke(
            ["account", "add", "WORK", "--user", identity["user"], "--origin", self.origin],
            identity,
            **env,
        )
        args = ["--account", "WORK", *self.download]
        self.invoke(args, dict(identity, user="other"), exit_code=2, calls=1, **env)
        self.assert_reads("/api/v1/account/identity")
        self.assertEqual(list(self.directory.iterdir()), [])
        self.invoke(args, identity, followups=[(200, ARTIFACTS), (200, content())], calls=3, **env)
        self.assert_reads("/api/v1/account/identity", ROUTE, ROUTE + "/82/content")
