"""Hybrid CLI contract against a disposable loopback API."""

import base64
import json
import tempfile
from pathlib import Path
from uuid import UUID

from test_distribution import content
from test_gp import EXAMPLE, FIXTURES, TOKEN, LoopbackCase
from test_tooling import REQUEST_ID

DATA = json.loads((FIXTURES / "spaces.json").read_bytes())
USER = dict(user="alice", scope="account", repo_id=None)
PROJECT = "/api/v1/repos/7"
SID = DATA["detail"]["id"]
SPACE = ["7", SID]
ROOT = PROJECT + "/spaces/" + SID
PREVIEW = DATA["preview"]
PLAN = PREVIEW["plan"]
SHA = PREVIEW["sha256"]
CONFIRM = ["--plan", PLAN, "--sha256", SHA]
VERSION = ["--version", "5"]
TIPS = [*VERSION, "--base-oid", "1" * 40, "--head-oid", "2" * 40]
PRIVATE = "Private review notes"
CREDENTIAL = "spc_" + "q" * 43


class SpaceTests(LoopbackCase):
    def private(self, args, reply=None, *, before=(), **kwargs):
        result = self.invoke(
            args,
            reply,
            preview=USER,
            followups=before,
            calls=kwargs.pop("calls", 2 + len(before)),
            GIT_PLATFORM_SPACE_TOKEN=CREDENTIAL,
            **kwargs,
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        for _, _, _, headers, _ in self.server.calls:
            self.assertEqual(headers.get("Authorization"), "Bearer " + TOKEN)
        self.assertNotIn(CREDENTIAL, result.stderr + result.stdout)
        return result

    def test_legacy_creation_and_explicit_modes_never_downgrade(self):
        old = ["repo", "create", "relay"]
        self.invoke(old, EXAMPLE["repo"])
        self.assertEqual(self.server.calls[0][1], "/api/v1/repos")
        self.assertEqual(self.server.calls[0][-1], dict(name="relay"))
        self.invoke([*old, "--request-id", REQUEST_ID], exit_code=2)
        for mode in ("private", "public", "hybrid"):
            args = [*old, "--mode", mode, "--request-id", REQUEST_ID]
            self.private(args, dict(id=7))
            self.assertEqual(self.server.calls[1][1], "/api/v1/repositories")
            self.assertEqual(
                self.server.calls[1][-1], dict(name="relay", mode=mode, request_id=REQUEST_ID)
            )
        denied = dict(code="not_found", detail=PRIVATE)
        for result in (
            self.private(args, denied, status=404, exit_code=1),
            self.invoke(["repo", "mode", "7"], denied, status=404, exit_code=1),
            self.invoke(["space", "list", "7"], denied, status=404, exit_code=1),
        ):
            self.assertIn("Older hosts", result.stderr)
            self.assertNotIn(PRIVATE, result.stderr)
        mode = self.invoke(["--anonymous", "repo", "mode", "7"], DATA["mode"], machine=True)
        self.assertEqual(json.loads(mode.stdout), DATA["mode"])
        self.assertNotIn("Authorization", self.server.calls[0][3])

    def test_private_review_can_exceed_the_default_response_limit(self):
        template = DATA["pull"]["comments"][0]
        comments = [dict(template, id=i, action="comment", body="x" * 16000) for i in range(1, 551)]
        response = dict(DATA["pull"], comments=comments)
        result = self.private(["space", "pr", "show", *SPACE, "1"], response, machine=True)
        self.assertEqual(json.loads(result.stdout), response)

    def test_read_examples_and_local_status_filter(self):
        detail = dict(
            DATA["detail"],
            clone_url=self.origin + "/git/spaces/7/" + SID + ".git",
            publishers=[dict(user="ben", base="main")],
        )
        for args, path, response, hint in (
            (["list", "7"], PROJECT + "/spaces", DATA["spaces"], "Release"),
            (["show", *SPACE], ROOT, detail, self.origin + "/repos/7/spaces/" + SID),
            (["access", *SPACE], ROOT, detail, "Publisher ben"),
            (["files", *SPACE], ROOT + "/files", dict(items=[DATA["file"]]), "build.bin"),
            (["branches", *SPACE], ROOT + "/branches", EXAMPLE["branches"], "fix/http"),
            (["tree", *SPACE, "--ref", "fix/http"], ROOT + "/tree", EXAMPLE["tree"], "notes.txt"),
            (
                ["blob", *SPACE, "--ref", "fix/http", "--path", "notes.txt"],
                ROOT + "/blob",
                EXAMPLE["blob"],
                "after",
            ),
            (["pr", "list", *SPACE], ROOT + "/pulls", DATA["pulls"], "Guide"),
            (["pr", "show", *SPACE, "1"], ROOT + "/pulls/1", DATA["pull"], "Looks good."),
            (["status", *SPACE], ROOT + "/status", DATA["status"], "public PR #3"),
            (["audit", *SPACE], ROOT + "/audit", DATA["audit"], "Added ben"),
        ):
            with self.subTest(args=args):
                result = self.private(["space", *args], response, machine=True)
                self.assertEqual(json.loads(result.stdout), response)
                method, url, params, _, body = self.server.calls[-1]
                self.assertEqual((method, url, body), ("GET", path, None))
                if args[0] in ("tree", "blob"):
                    self.assertEqual(
                        params,
                        dict(ref=["fix/http"], path=["" if args[0] == "tree" else "notes.txt"]),
                    )
                self.assertIn(hint, self.private(["space", *args], response).stdout)
        filtered = self.private(
            ["space", "status", *SPACE, "--branch", "main"], DATA["status"], machine=True
        )
        self.assertEqual(self.server.calls[-1][2], {})
        self.assertEqual(json.loads(filtered.stdout), dict(items=[DATA["status"]["items"][1]]))
        unavailable = dict(DATA["pull"], base_oid=None, head_oid=None, files=[], patch=None)
        self.assertIn(
            "unavailable", self.private(["space", "pr", "show", *SPACE, "1"], unavailable).stdout
        )
        active = dict(DATA["status"]["items"][0], state="installed", pull=None)
        self.assertIn(
            "already", self.private(["space", "status", *SPACE], dict(items=[active])).stdout
        )

    def test_plan_shortcuts_and_generic_inputs(self):
        cases = (
            ("create", None, dict(name="Release", base=""), ["create", "7", "--name", "Release"]),
            (
                "invite",
                SID,
                json.loads(DATA["preview_request"]["input"]),
                ["invite", "preview", *SPACE, "--user", "eve", "--role", "reviewer"],
            ),
            (
                "invite",
                SID,
                dict(user="", team="lab", role="contributor"),
                ["invite", "preview", *SPACE, "--team", "lab", "--role", "contributor"],
            ),
            ("consent", SID, dict(token_id="7"), ["consent", *SPACE, "--token-id", "7"]),
            (
                "rule",
                SID,
                dict(
                    branch="candidate",
                    base="main",
                    paths=["guide", "docs/"],
                    pushers=["ben", "alice"],
                    additions=True,
                    deletions=False,
                ),
                [
                    "rule",
                    "preview",
                    *SPACE,
                    "--branch",
                    "candidate",
                    "--base",
                    "main",
                    "--path",
                    "guide",
                    "--path",
                    "docs/",
                    "--pusher",
                    "ben",
                    "--pusher",
                    "alice",
                    "--additions",
                ],
            ),
            ("pause", SID, dict(rule_id="7"), ["rule", "pause", *SPACE, "7"]),
            ("copy", SID, dict(file_id="7", destination="f" * 32), None),
            ("mode", None, dict(name="alice/garden", mode="public", seal=SID), None),
            ("scope", None, dict(branches=["main"], paths=["src/"]), None),
            ("acknowledge", None, {}, None),
            ("delegate", None, dict(user="ben", enabled=True), None),
            ("remove", SID, dict(user="ben"), None),
            ("restore", SID, {}, None),
            ("publisher", SID, dict(user="ben", base="main", enabled=True), None),
        )
        for action, sid, values, shortcut in cases:
            with self.subTest(action=action):
                preview = dict(PREVIEW, action=action, space=sid)
                generic = ["plan", "7", action, "--input", "-"] + (["--space", sid] if sid else [])
                for args in [generic] + ([shortcut] if shortcut else []):
                    result = self.private(
                        ["space", *args], preview, machine=True, stdin=json.dumps(values)
                    )
                    self.assertEqual(json.loads(result.stdout), preview)
                    method, path, _, _, body = self.server.calls[-1]
                    self.assertEqual((method, path), ("POST", PROJECT + "/space-preview"))
                    self.assertEqual(json.loads(body.pop("input")), values)
                    self.assertEqual(body, dict(action=action, space=sid or ""))
                    self.assertFalse(result.stderr)
        preview = dict(PREVIEW, details=["read\x1b[31m\n$(something)"])
        result = self.private(["space", *cases[1][-1]], preview)
        self.assertNotIn("\x1b", result.stdout)
        self.assertIn("alice, ben, eve", result.stdout)
        self.assertIn(f"gp space confirm 7 --plan {PLAN} --sha256 {SHA}", result.stdout)

    def test_confirm_alias_checks_plan_actor_action_target_and_digest(self):
        for name in ("invite", "rule", None):
            before = [(200, dict(PREVIEW, action=name))] if name else []
            args = ["space", name, "confirm", *SPACE] if name else ["space", "confirm", "7"]
            result = self.private([*args, *CONFIRM], DATA["confirmed"], before=before, machine=True)
            self.assertEqual(json.loads(result.stdout), DATA["confirmed"])
            if name:
                self.assertEqual(self.server.calls[1][1], PROJECT + "/space-plans/" + PLAN)
            self.assertEqual(self.server.calls[-1][1], PROJECT + "/space-confirm")
            request_id = json.loads(result.stderr)["request_id"]
            UUID(request_id)
            self.assertEqual(
                self.server.calls[-1][-1], dict(plan=PLAN, sha256=SHA, request_id=request_id)
            )
        for override in (
            dict(action="rule"),
            dict(space="f" * 32),
            dict(actor="bob"),
            dict(sha256="0" * 64),
            dict(plan="e" * 32),
        ):
            self.private(
                ["space", "invite", "confirm", *SPACE, *CONFIRM],
                dict(PREVIEW, **override),
                exit_code=3,
            )
            self.assertEqual(self.server.calls[-1][0], "GET")
        result = self.private(
            ["space", "confirm", "7", *CONFIRM, "--request-id", REQUEST_ID],
            status=None,
            exit_code=3,
        )
        self.assertIn("--request-id " + REQUEST_ID, result.stderr)
        self.assertNotIn("Outcome unknown. Check repo list", result.stderr)
        self.assertNotIn("--sha256", result.stderr)

    def test_invalid_input_stays_local(self):
        for args in (
            ["show", "01", SID],
            ["show", "7", SID.upper()],
            ["show", "7", "../file"],
            ["tree", *SPACE, "--ref", "refs/../x"],
            ["blob", *SPACE, "--ref", "main", "--path", "../x"],
            ["invite", "preview", *SPACE, "--user", "alice", "--team", "lab", "--role", "viewer"],
            ["consent", *SPACE, "--token-id", "0"],
            ["confirm", "7", "--plan", PLAN, "--sha256", "z" * 64],
            ["upload", *SPACE, "private", "--version", "1", "--request-id", REQUEST_ID],
            ["pr", "create", *SPACE, *TIPS, "--base", "main", "--head", "main", "--title", "text"],
            ["pr", "comment", *SPACE, "1", *TIPS, "--generation", "1", "--body", " "],
            ["pr", "merge", *SPACE, "1", *TIPS, "--generation", "1", "--body", PRIVATE],
            ["pr", "approve", *SPACE, "1", *TIPS, "--generation", "1", "--generation", "2"],
            ["show", "7", SID, "--token", PRIVATE],
        ):
            result = self.invoke(["space", *args], exit_code=2)
            self.assertNotIn(PRIVATE, result.stderr)
        for action, raw in (
            ("scope", '{"paths":["*"],"branches":[]}'),
            ("scope", '{"paths":["../bad"],"branches":[]}'),
            ("delegate", '{"user":"ben","enabled":"true"}'),
            ("delegate", '{"user":"ben","enabled":true,"enabled":false}'),
            ("delegate", '{"user":"ben","enabled":true,"password":"secret"}'),
            ("acknowledge", " " * (1024 * 1024 + 1)),
            ("restore", "{}"),
            ("mode", '{"name":"alice/garden","mode":"private","seal":"wrong"}'),
        ):
            self.invoke(["space", "plan", "7", action, "--input", "-"], stdin=raw, exit_code=2)

    def test_reviews_pin_the_space_version_generation_and_both_tips(self):
        create = [
            "space",
            "pr",
            "create",
            *SPACE,
            *TIPS,
            "--base",
            "main",
            "--head",
            "candidate",
            "--title",
            "Guide",
        ]
        self.private(create, dict(number=1))
        payload = self.server.calls[-1][-1]
        self.assertEqual(self.server.calls[-1][1], ROOT + "/pulls")
        self.assertEqual(
            payload,
            dict(
                title="Guide",
                head="candidate",
                base="main",
                body="",
                version="5",
                base_oid="1" * 40,
                head_oid="2" * 40,
                request_id=str(UUID(payload["request_id"])),
            ),
        )
        for action in ("approve", "comment", "request-changes", "merge", "close", "reopen"):
            body = PRIVATE if action in ("approve", "comment", "request-changes") else ""
            args = [
                "space",
                "pr",
                action,
                *SPACE,
                "1",
                *TIPS,
                "--generation",
                "2",
                "--body",
                body,
                "--request-id",
                REQUEST_ID,
            ]
            result = self.private(args, dict(ok=True))
            self.assertNotIn(PRIVATE, result.stderr)
            self.assertEqual(self.server.calls[-1][1], ROOT + "/pulls/1/actions")
            self.assertEqual(
                self.server.calls[-1][-1],
                dict(
                    action=action.replace("-", "_"),
                    version="5",
                    base_oid="1" * 40,
                    head_oid="2" * 40,
                    body=body,
                    generation="2",
                    request_id=REQUEST_ID,
                ),
            )
        stale = self.private(
            create, dict(code="space_changed", detail=PRIVATE), status=409, exit_code=1
        )
        self.assertIn("new version", stale.stderr)
        self.assertNotIn(PRIVATE, stale.stderr)
        self.assertNotIn("Outcome unknown", stale.stderr)

    def test_file_bytes_receipts_and_atomic_verified_download(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = folder / "build.bin"
        source.write_bytes(b"abc")
        args = ["space", "upload", *SPACE, source, *VERSION]
        result = self.private(args, dict(id=1), machine=True)
        notice = json.loads(result.stderr)
        sha = DATA["file"]["sha256"]
        self.assertEqual(notice["sha256"], sha)
        self.assertNotIn("build.bin", result.stderr)
        _, path, _, headers, body = self.server.calls[-1]
        self.assertEqual((path, body), (ROOT + "/files", b"abc"))
        metadata = json.loads(base64.urlsafe_b64decode(headers["X-Upload-Metadata"] + "=="))
        self.assertEqual(
            metadata,
            dict(
                filename="build.bin",
                size="3",
                version="5",
                sha256=sha,
                request_id=notice["request_id"],
            ),
        )
        retry = [*args, "--request-id", notice["request_id"], "--sha256", sha]
        lost = self.private(retry, status=None, exit_code=3)
        self.assertIn("--sha256 " + sha, lost.stderr)
        self.assertNotIn("build.bin", lost.stderr)
        source.write_bytes(b"xyz")
        self.invoke(retry, exit_code=2)
        dest = folder / "received"
        download = ["space", "download", *SPACE, "1", "--output", dest]
        for bad in (content(b"xyz"), content(omit=["X-Content-SHA256"])):
            self.private(download, before=[(200, DATA["file"]), (200, bad)], exit_code=3, calls=3)
            self.assertFalse(dest.exists())
        result = self.private(
            download, before=[(200, DATA["file"]), (200, content())], machine=True, calls=3
        )
        self.assertEqual(json.loads(result.stdout), DATA["file"])
        self.assertEqual(dest.read_bytes(), b"abc")
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.server.calls[-1][1], ROOT + "/files/1/content")
        for action, suffix in (("withdraw", "files/1/withdraw"), ("revoke", "tokens/1/revoke")):
            self.private(["space", action, *SPACE, "1", *VERSION], dict(ok=True))
            self.assertEqual(self.server.calls[-1][1], ROOT + "/" + suffix)
            self.assertEqual(self.server.calls[-1][-1]["version"], "5")

    def test_credentials_errors_and_malformed_responses_never_disclose_private_details(self):
        args = ["space", "show", *SPACE]
        self.invoke(args, dict(USER, scope="write", repo_id=7), exit_code=2, calls=1)
        self.invoke(["--anonymous", *args], exit_code=2)
        self.invoke(["repo", "list"], exit_code=2, GIT_PLATFORM_TOKEN=CREDENTIAL)
        for status, code in (
            (401, "invalid_credentials"),
            (403, "forbidden"),
            (404, "not_found"),
            (503, "private_data"),
        ):
            error = dict(code=code, detail=PRIVATE + CREDENTIAL)
            result = self.private(args, error, status=status, exit_code=1, machine=True)
            self.assertNotIn(PRIVATE, result.stderr)
            self.assertNotIn("private_data", result.stderr)
            self.assertEqual(json.loads(result.stderr)["status"], status)
        for command, bad in (
            (
                args,
                dict(
                    DATA["detail"],
                    clone_url=self.origin + "/git/spaces/7/" + SID + ".git",
                    token=CREDENTIAL,
                ),
            ),
            (["space", "pr", "show", *SPACE, "1"], dict(DATA["pull"], head_oid=None)),
            (["space", "pr", "show", *SPACE, "1"], dict(DATA["pull"], body=CREDENTIAL)),
            (["space", "pr", "show", *SPACE, "1"], dict(DATA["pull"], body=TOKEN)),
            (["space", "audit", *SPACE], dict(items=DATA["audit"]["items"] * 51)),
            (["space", "status", *SPACE], dict(items=[dict(DATA["status"]["items"][1], pull=4)])),
            (["space", "files", *SPACE], dict(items=[dict(DATA["file"], size=True)])),
            (["space", "list", "7"], b'{"items":[],"items":[]}'),
        ):
            self.private(command, bad, exit_code=3, machine=True)
