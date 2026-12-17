import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
BODY = EXAMPLES["artifact_promote_request"]
ASSET = EXAMPLES["artifact_promoted"]
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
PATH = REPOS + "/7/actions/runs/51/artifacts/81/promote"
PROMOTE = ["actions", "artifact", "promote", "7", "51", "81"]
OPTIONS = [
    "--release",
    "17",
    "--filename",
    "dist",
    "--sha256",
    BODY["sha256"],
    "--visibility",
    "private",
]
COMMAND = PROMOTE + OPTIONS
REPLAY = [*COMMAND, "--request-id", BODY["request_id"]]


class ActionsPromote(LoopbackCase):
    def post(self):
        method, path, query, headers, body = self.server.calls[-1]
        self.assertEqual((method, path, query), ("POST", PATH, {}))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json")
        return body

    def test_exact_post_and_receipt(self):
        result = self.invoke(REPLAY, ASSET, machine=True)
        self.assertEqual(self.post(), BODY)
        self.assertEqual(json.loads(result.stdout), ASSET)
        notice = json.loads(result.stderr)
        self.assertEqual(notice["request_id"], BODY["request_id"])
        for part in (
            "repository 7",
            "run 51",
            "artifact 81",
            "release 17",
            "private",
            "dist",
            BODY["sha256"],
        ):
            self.assertIn(part, notice["warning"])

        args = [*COMMAND[:-1], "public"]
        args[args.index("dist")] = "Build  3.0-x_1.zip"
        result = self.invoke(args, ASSET)
        body = self.post()
        self.assertEqual(uuid.UUID(body["request_id"]).version, 4)
        self.assertEqual(
            body,
            dict(
                BODY,
                filename="Build  3.0-x_1.zip",
                visibility="public",
                request_id=body["request_id"],
            ),
        )
        self.assertIn(body["request_id"], result.stderr)
        self.assertIn("public", result.stderr)
        self.assertIn("after withdrawal", result.stderr)
        self.assertIn("asset 91", result.stdout)
        self.assertIn("release 17", result.stdout)

    def test_unknown_outcome_requires_an_explicit_identical_retry(self):
        for status, reply in (
            (None, None),
            (200, b'{"id":91,"id":92}'),
            (200, b"\xffraw-secret"),
            (201, ASSET),
            (200, []),
            (200, {}),
            (200, {"id": True}),
            (200, {"id": 0}),
            (200, {"id": -1}),
            (200, {"id": "91"}),
            (200, {"id": 1.5}),
            (200, dict(ASSET, extra="raw-secret")),
        ):
            with self.subTest(status=status, reply=reply):
                result = self.invoke(COMMAND, reply, status=status, exit_code=3, machine=True)
                notice, error = map(json.loads, result.stderr.splitlines())
                body = self.post()
                self.assertEqual(notice["request_id"], body["request_id"])
                self.assertEqual(error["request_id"], body["request_id"])
                for part in ("Outcome unknown", "identical command", "credentials", BODY["sha256"]):
                    self.assertIn(part, error["detail"])
                self.assertNotIn("raw-secret", result.stderr)
                self.invoke([*COMMAND, "--request-id", body["request_id"]], ASSET)
                self.assertEqual(self.post(), body)

    def test_local_refusals(self):
        for index, invalid in (
            (3, "0"),
            (4, "01"),
            (5, "-1"),
            (7, "0"),
            (7, "01"),
            (7, "1" * 19),
            (9, " x"),
            (9, "x "),
            (9, "x."),
            (9, "x+y"),
            (9, "x" * 121),
            (9, "x\x1b[2J"),
            (11, BODY["sha256"].upper()),
            (11, "0" * 63),
            (13, "PUBLIC"),
            (15, BODY["request_id"].upper()),
            (15, "no"),
        ):
            with self.subTest(index=index, invalid=invalid):
                args = REPLAY.copy()
                args[index] = invalid
                self.assertNotIn("\x1b", self.invoke(args, exit_code=2).stderr)
        for i in range(0, len(OPTIONS), 2):
            self.invoke(PROMOTE + OPTIONS[:i] + OPTIONS[i + 2 :], exit_code=2)
            self.invoke(COMMAND + OPTIONS[i : i + 2], exit_code=2)
        self.invoke(["--anonymous", *COMMAND], exit_code=2)
        for prefix in ("pkg_", "run_"):
            token = prefix + "a" * 43
            result = self.invoke(COMMAND, GIT_PLATFORM_TOKEN=token, exit_code=2)
            self.assertNotIn(token, result.stderr)

    def test_refusals_are_safe_and_actionable(self):
        for status, code, part in (
            (404, "not_found", "Older servers"),
            (403, "forbidden", "writer access"),
            (409, "request_id_conflict", "identical command"),
            (409, "source_mismatch", "tested commit"),
            (409, "visibility_changed", "gp repo show 7"),
            (409, "publication_exists", "gp release assets 7 17"),
            (400, "digest_mismatch", "SHA-256"),
            (409, "artifact_changed", "filename"),
            (409, "artifact_not_promotable", "expiry"),
            (409, "artifact_name_unsupported", "release filename"),
        ):
            with self.subTest(code=code):
                reply = dict(code=code, detail="Refused\x1b[2J\u202e" + TOKEN)
                result = self.invoke(REPLAY, reply, status=status, exit_code=1)
                self.assertIn(part, result.stderr)
                self.assertNotIn("\x1b", result.stderr)
                self.assertNotIn("\u202e", result.stderr)
                self.assertEqual(self.post(), BODY)

    def test_named_account_verification_and_guidance(self):
        env = {
            "HOME": self.enterContext(tempfile.TemporaryDirectory()),
            "GIT_PLATFORM_TOKEN_WORK": TOKEN,
        }
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        args = ["--account", "WORK", *REPLAY]
        self.invoke(args, dict(IDENTITY, user="other"), exit_code=2, calls=1, **env)
        self.assertEqual(self.server.calls[0][:2], ("GET", "/api/v1/account/identity"))
        for status, reply, exit_code, part in (
            (
                404,
                dict(code="not_found", detail="Missing"),
                1,
                "gp --account WORK release show 7 17",
            ),
            (200, {}, 3, "Keep --account WORK and GIT_PLATFORM_TOKEN_WORK"),
        ):
            result = self.invoke(
                args, IDENTITY, followups=[(status, reply)], calls=2, exit_code=exit_code, **env
            )
            self.assertEqual(self.server.calls[0][:2], ("GET", "/api/v1/account/identity"))
            self.assertEqual(self.post(), BODY)
            self.assertIn(part, result.stderr)
