import json
import os
import ssl
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from test_gp import (
    BROWSE,
    CLI,
    COLLAB,
    CREATE,
    CREATE_ISSUE,
    DISCUSSION,
    EXAMPLE,
    FIXTURES,
    INBOX,
    NEW,
    PATCH,
    REPOS,
    SEARCH,
    SHOW_ISSUE,
    TOKEN,
    LoopbackCase,
)

EXAMPLES = json.loads((FIXTURES / "identity.json").read_text())
REPO = REPOS + "/7"
OWNER = EXAMPLES["private"]
VISITOR = EXAMPLES["explore"]["items"][0]
PUBLIC = ["--anonymous", "explore"]
SHOW = ["repo", "show", "7"]
PUBLISH = ["repo", "visibility", "7", "public", "--confirm", "lab/relay"]
ACCESS = ["access", "list", "7"]
AUDIT = ["access", "audit", "7"]
TOKENS = ["auth", "tokens"]
GRANT = ["access", "set", "7", "alex", "reader"]
REQUEST = ["access", "request", "8"]
DECIDE = ["access", "decide", "7", "alex", "approve"]
TEAM = ["team", "set", "7", "maintainers", "writer"]
MEMBER = ["team", "member", "7", "maintainers", "alex", "add"]


class IdentityTests(LoopbackCase):
    def test_all_guest_reads_ignore_credentials(self):
        for args, response in (
            (["explore"], EXAMPLES["explore"]),
            (["repo", "show", "8"], VISITOR),
            (["branches", "7"], EXAMPLE["branches"]),
            (["tree", *BROWSE], EXAMPLE["tree"]),
            (["blob", *BROWSE], EXAMPLE["blob"]),
            (SEARCH, COLLAB["search"]),
            (["issue", "list", "7"], COLLAB["pull_issues"]),
            (SHOW_ISSUE, COLLAB["issue"]),
            (["pr", "list", "7"], EXAMPLE["pulls"]),
            (["pr", "show", "7", "42"], EXAMPLE["detail"]),
            (["pr", "files", "7", "42"], EXAMPLE["files"]),
            (PATCH, EXAMPLE["patch"]),
            (["pr", "issues", "7", "42"], COLLAB["pull_issues"]),
            (DISCUSSION, COLLAB["threads"]),
        ):
            with self.subTest(args=args):
                result = self.invoke(
                    ["--anonymous", *args],
                    response,
                    machine=True,
                    GIT_PLATFORM_TOKEN="invalid\r\nheader",
                )
                self.assertEqual(json.loads(result.stdout), response)
                method, _, _, headers, body = self.server.calls[0]
                self.assertEqual((method, body), ("GET", None))
                self.assertNotIn("Authorization", headers)
                self.assertNotIn("Cookie", headers)

    def test_anonymous_and_explicit_denials_do_not_fall_back(self):
        error = {"code": "auth_required", "detail": "Sign in."}
        for token in (None, "", TOKEN, "auth_required", "Sign"):
            result = self.invoke(
                ["--anonymous", *DISCUSSION],
                error,
                status=401,
                machine=True,
                exit_code=1,
                GIT_PLATFORM_TOKEN=token,
            )
            self.assertEqual(json.loads(result.stderr), dict(error, status=401))
            self.assertNotIn("Authorization", self.server.calls[0][3])
        result = self.invoke(
            ["--anonymous", *SEARCH],
            EXAMPLES["limited"],
            status=429,
            machine=True,
            exit_code=1,
            GIT_PLATFORM_TOKEN=None,
        )
        self.assertEqual(json.loads(result.stderr), dict(EXAMPLES["limited"], status=429))
        result = self.invoke(PUBLIC, b"not JSON", status=503, machine=True, exit_code=1)
        self.assertEqual(json.loads(result.stderr)["code"], "http_error")
        denied = dict(error, code="invalid_credentials")
        result = self.invoke(["explore"], denied, status=401, machine=True, exit_code=1)
        self.assertEqual(json.loads(result.stderr), dict(denied, status=401))
        self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + TOKEN)
        for args in (SHOW, ["explore"], TOKENS, GRANT):
            self.invoke(args, GIT_PLATFORM_TOKEN=None, exit_code=2)

    def test_anonymous_private_commands_and_mutations_never_connect(self):
        for args in (
            ["repo", "list"],
            ["repo", "create", "test"],
            PUBLISH,
            ACCESS,
            AUDIT,
            TOKENS,
            GRANT,
            REQUEST,
            DECIDE,
            TEAM,
            MEMBER,
            INBOX,
            CREATE_ISSUE,
            NEW,
            CREATE,
            ["notifications", "done", "12"],
            PUBLIC,
        ):
            with self.subTest(args=args):
                result = self.invoke(["--anonymous", *args], exit_code=2, machine=True)
                self.assertEqual(json.loads(result.stderr)["code"], "usage")

    def test_repository_access_is_effective_for_this_credential(self):
        for key, expected in (
            ("private", "owner"),
            ("read_token", "reader (read-only)"),
            ("downgraded_write_token", "reader (can comment)"),
            ("signed_in_visitor", "visitor (can request access)"),
        ):
            repo = EXAMPLES[key]
            args = ["repo", "show", str(repo["id"])]
            result = self.invoke(args, repo)
            self.assertEqual(self.server.calls[0][1], REPOS + "/" + str(repo["id"]))
            self.assertIn(
                f"{repo['id']}  lab/{repo['name']}  {repo['visibility']}  {expected}", result.stdout
            )
            self.assertTrue(result.stdout.strip().endswith(repo["clone_url"]))
            self.assertEqual(json.loads(self.invoke(args, repo, machine=True).stdout), repo)
        member = self.invoke(["explore"], EXAMPLES["member_explore"])
        self.assertIn("writer (can push)", member.stdout)
        self.assertIn("visitor (read-only)", self.invoke(PUBLIC, EXAMPLES["explore"]).stdout)

    def test_paged_reads_human_and_json(self):
        issuance = EXAMPLES["tokens"]["items"][0]["issuance_id"]
        for args, route, key, expected, cursor, flag, start in (
            (PUBLIC, "/api/v1/explore", "explore", ["lab/example", "visitor"], 8, "--before", "9"),
            (
                AUDIT,
                REPO + "/audit",
                "audit",
                ["lab", "maintainers / alex", "Grant reader", "(operator)"],
                1,
                "--before",
                "3",
            ),
            (
                ACCESS,
                REPO + "/access",
                "access",
                [
                    "alex  reader",
                    "maintainers  writer",
                    "alex, river",
                    "jules",
                    "2026-12-12T18:03:00Z",
                ],
                "alex",
                "--after",
                "aaron",
            ),
            (
                TOKENS,
                "/api/v1/account/tokens",
                "tokens",
                ["1  account", "2  read", "repo 7", issuance],
                1,
                "--before",
                "3",
            ),
        ):
            with self.subTest(args=args):
                page = EXAMPLES[key]
                result = self.invoke(args, page, machine=True)
                self.assertEqual(json.loads(result.stdout), page)
                method, path, query, headers, body = self.server.calls[0]
                self.assertEqual((method, path, query, body), ("GET", route, {}, None))
                self.assertEqual(
                    headers.get("Authorization"), None if args == PUBLIC else "Bearer " + TOKEN
                )
                result = self.invoke([*args, flag, start], dict(page, next=cursor))
                self.assertEqual(self.server.calls[0][2], {flag[2:]: [start]})
                for fragment in expected:
                    self.assertIn(fragment, result.stdout)
                self.assertIn(f"gp {' '.join(args)} {flag} {cursor}", result.stdout)
                self.assertNotIn(flag, self.invoke(args, page).stdout)
                empty = {field: [] for field in page if field != "next"}
                self.assertNotIn(flag, self.invoke(args, dict(empty, next=None)).stdout)

    def test_visibility_checks_current_target_and_announces_consequences(self):
        for current, intended, warning in (
            ("private", "public", "history"),
            ("public", "private", "clones"),
        ):
            args = [*PUBLISH[:3], intended, *PUBLISH[4:]]
            preview = dict(OWNER, visibility=current)
            result = self.invoke(args, EXAMPLES["ack"], preview=preview, calls=2)
            self.assertIn(f"lab/relay  {current} -> {intended}", result.stderr)
            self.assertIn(warning, result.stderr)
            for subject in ("releases", "assets", "packages", "copies"):
                self.assertIn(subject, result.stderr)
            if intended == "public":
                self.assertIn("member-only", result.stderr)
            self.assertIn("acknowledged", result.stdout)
            read, write = self.server.calls
            self.assertEqual(read[:3], ("GET", REPO, {}))
            self.assertEqual(write[:3], ("POST", REPO + "/visibility", {}))
            self.assertEqual(read[3]["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(write[3]["Authorization"], "Bearer " + TOKEN)
            request_id = write[4]["request_id"]
            self.assertIn(request_id, result.stderr)
            self.assertEqual(
                write[4], dict(request_id=request_id, visibility=intended, confirm="lab/relay")
            )
        self.invoke([*PUBLISH[:-1], "lab/other"], OWNER, calls=1, exit_code=2)
        self.assertEqual(self.server.calls[0][0], "GET")
        for response, status, exit_code in (
            (dict(OWNER, id=8), 200, 3),
            (dict(code="repository_not_found", detail="Unavailable."), 404, 1),
            (None, None, 3),
        ):
            result = self.invoke(PUBLISH, response, status=status, exit_code=exit_code)
            self.assertEqual(self.server.calls[0][0], "GET")
            self.assertNotIn("Outcome unknown", result.stderr)

    def test_writes_replay_only_with_the_original_payload_and_id(self):
        for args, path, fields in (
            (GRANT, REPO + "/access", dict(user="alex", role="reader")),
            ([*GRANT[:-1], "none"], REPO + "/access", dict(user="alex", role="none")),
            (REQUEST, REPOS + "/8/requests", {}),
            (DECIDE, REPO + "/requests/decision", dict(user="alex", decision="approve")),
            (
                [*DECIDE[:-1], "deny"],
                REPO + "/requests/decision",
                dict(user="alex", decision="deny"),
            ),
            (TEAM, REPO + "/teams", dict(name="maintainers", role="writer")),
            ([*TEAM[:-1], "none"], REPO + "/teams", dict(name="maintainers", role="none")),
            (MEMBER, REPO + "/teams/members", dict(name="maintainers", user="alex", action="add")),
            (
                [*MEMBER[:-1], "remove"],
                REPO + "/teams/members",
                dict(name="maintainers", user="alex", action="remove"),
            ),
            (PUBLISH, REPO + "/visibility", dict(visibility="public", confirm="lab/relay")),
        ):
            with self.subTest(args=args):
                options = {"preview": OWNER, "calls": 2} if args == PUBLISH else {}
                lost = self.invoke(args, status=None, exit_code=3, machine=True, **options)
                notices = [json.loads(line) for line in lost.stderr.splitlines()]
                if args == PUBLISH:
                    preview = notices.pop(0)
                    self.assertEqual(preview["current"], "private")
                    self.assertEqual(preview["intended"], "public")
                    self.assertIn("reviews", preview["warning"])
                notice, error = notices
                key = notice["request_id"]
                self.assertEqual(uuid.UUID(key).version, 4)
                self.assertEqual(error["request_id"], key)
                self.assertIn("--request-id " + key, error["detail"])
                method, target, query, headers, body = self.server.calls[-1]
                self.assertEqual((method, target, query), ("POST", path, {}))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(body, dict(fields, request_id=key))
                retry = [*args, "--request-id", key]
                success = self.invoke(retry, EXAMPLES["ack"], machine=True, **options)
                self.assertEqual(json.loads(success.stdout), EXAMPLES["ack"])
                self.assertEqual(self.server.calls[-1][4], body)
                self.assertEqual(self.server.calls[-1][1], path)

    def test_permissions_and_conflicts_on_replay(self):
        for args, status, code in (
            (GRANT, 403, "forbidden"),
            (REQUEST, 403, "forbidden"),
            (MEMBER, 404, "not_found"),
            (DECIDE, 409, "request_id_conflict"),
            (TEAM, 413, "limit_exceeded"),
            (GRANT, 400, "invalid_input"),
            (REQUEST, 404, "repository_not_found"),
            (PUBLISH, 403, "forbidden"),
        ):
            options = {"preview": OWNER, "calls": 2} if args == PUBLISH else {}
            key = str(uuid.uuid4())
            response = dict(code=code, detail="Denied.")
            result = self.invoke(
                [*args, "--request-id", key],
                response,
                status=status,
                machine=True,
                exit_code=1,
                **options,
            )
            self.assertEqual(
                json.loads(result.stderr.splitlines()[-1]),
                dict(response, status=status, request_id=key),
            )
        for args in (ACCESS, AUDIT, TOKENS):
            result = self.invoke(
                args,
                dict(code="forbidden", detail="Denied."),
                status=403,
                machine=True,
                exit_code=1,
            )
            self.assertEqual(json.loads(result.stderr)["code"], "forbidden")
        result = self.invoke(
            ACCESS, dict(code="forbidden", detail="Denied."), status=403, exit_code=1
        )
        self.assertIn("gp repo show 7", result.stderr)

    def test_invalid_inputs_stay_local(self):
        for args in (
            ["explore", "--before", "0"],
            [*TOKENS, "--before", "01"],
            [*AUDIT, "--before", "1", "--before", "2"],
            [*ACCESS, "--after", "a", "--after", "b"],
            [*ACCESS, "--after", "a&b"],
            [*ACCESS, "--after", ""],
            [*ACCESS, "--after", "_a"],
            [*SHOW[:-1], "00"],
            [*GRANT[:-1], "owner"],
            [*GRANT[:-2], "A", "reader"],
            [*TEAM[:-2], "a" * 65, "writer"],
            [*TEAM[:-1], "owner"],
            [*MEMBER[:-1], "delete"],
            [*MEMBER[:-2], "é", "add"],
            [*DECIDE[:-1], "accept"],
            [*REQUEST, "--request-id", "bad"],
            [*GRANT, "--request-id", str(uuid.uuid4()), "--request-id", str(uuid.uuid4())],
            PUBLISH[:-2],
            [*PUBLISH[:-1], "relay"],
            [*PUBLISH[:-1], "lab/../other"],
            [*PUBLISH, "--confirm", "lab/relay"],
            [*PUBLISH[:3], "yes", *PUBLISH[4:]],
            ["auth", "issue"],
            ["auth", "revoke", "1"],
        ):
            with self.subTest(args=args):
                result = self.invoke(args, exit_code=2, machine=True)
                self.assertEqual(json.loads(result.stderr)["code"], "usage")

    def test_malformed_permissions_and_repository_links_fail_closed(self):
        for args, response in (
            (SHOW, dict(OWNER, id=8)),
            (SHOW, dict(OWNER, can_push=1)),
            (SHOW, dict(OWNER, can_collaborate=False)),
            (SHOW, dict(OWNER, role="writer")),
            (SHOW, dict(OWNER, role="reader")),
            (SHOW, dict(OWNER, visibility="internal")),
            (SHOW, dict(OWNER, can_request_access=True)),
            (SHOW, {k: v for k, v in OWNER.items() if k != "can_administer"}),
            (SHOW, dict(OWNER, clone_url="http://user@127.0.0.1:8000/git/lab/relay.git")),
            (SHOW, dict(OWNER, clone_url=OWNER["clone_url"] + "?credential=bad")),
            (SHOW, dict(OWNER, clone_url=OWNER["clone_url"] + "\x1b")),
            (SHOW, dict(OWNER, token="sensitive")),
            (PUBLIC, EXAMPLES["member_explore"]),
            (PUBLIC, dict(items=[EXAMPLES["signed_in_visitor"]], next=None)),
            (["explore"], dict(items=[OWNER], next=None)),
            (["repo", "list"], dict(items=[EXAMPLES["signed_in_visitor"]])),
            (["repo", "create", "relay"], dict(OWNER, visibility="public")),
            (["--anonymous", *SHOW], OWNER),
        ):
            with self.subTest(args=args):
                result = self.invoke(args, response, machine=True, exit_code=3)
                self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")

    def test_malformed_pages_and_metadata_are_never_printed(self):
        access = EXAMPLES["access"]
        grant = access["members"][0]
        team = access["teams"][0]
        request = access["requests"][0]
        token, legacy = EXAMPLES["tokens"]["items"]
        event = EXAMPLES["audit"]["items"][0]
        for args, response in (
            (ACCESS, dict(access, members=[grant, grant])),
            (ACCESS, dict(access, members=[dict(grant, role="owner")])),
            (ACCESS, dict(access, next="zoe")),
            ([*ACCESS, "--after", "alex"], access),
            (ACCESS, dict(access, teams=[dict(team, members=["river", "alex"])])),
            (ACCESS, dict(access, teams=[dict(team, members=["alex", "alex"])])),
            (ACCESS, dict(access, teams=[dict(team, members=["Bad"])])),
            (ACCESS, dict(access, teams=[team, dict(team, name="alpha")])),
            (
                ACCESS,
                dict(
                    access,
                    teams=[
                        dict(team, members=[f"a{i:03}" for i in range(1000)]),
                        dict(team, name="other"),
                    ],
                ),
            ),
            (ACCESS, dict(access, requests=[dict(request, created_at="bad")])),
            (ACCESS, dict(access, requests=[request, request])),
            (ACCESS, dict(access, members=[dict(grant, user=f"a{i:04}") for i in range(1001)])),
            (TOKENS, dict(items=[EXAMPLES["created_token"]], next=None)),
            (TOKENS, dict(items=[dict(token, issuance_id=None)], next=None)),
            (TOKENS, dict(items=[dict(token, issuance_id="abc")], next=None)),
            (TOKENS, dict(items=[dict(token, repo_id=True)], next=None)),
            (TOKENS, dict(items=[dict(token, scope="owner")], next=None)),
            (TOKENS, dict(items=[dict(legacy, repo_id=7)], next=None)),
            (TOKENS, dict(items=[dict(legacy, issuance_id=token["issuance_id"])], next=None)),
            (TOKENS, dict(items=[token, dict(token, id=1)], next=None)),
            (TOKENS, dict(items=[legacy, token], next=None)),
            (TOKENS, dict(items=[legacy], next=True)),
            (AUDIT, dict(items=[dict(event, actor="Bad")], next=None)),
            (AUDIT, dict(items=[dict(event, action=" ")], next=None)),
            (AUDIT, dict(items=[dict(event, subject="x" * 201)], next=None)),
            (AUDIT, dict(items=[dict(event, action="\0")], next=None)),
            (AUDIT, dict(items=[dict(event, subject="\ud800")], next=None)),
            (AUDIT, dict(items=[dict(event, created_at=None)], next=None)),
            (AUDIT, dict(items=[dict(event, id=i) for i in range(51, 0, -1)], next=None)),
            ([*AUDIT, "--before", "2"], EXAMPLES["audit"]),
            (PUBLIC, dict(items=[VISITOR], next=7)),
            (PUBLIC, dict(items=[VISITOR, VISITOR], next=None)),
            ([*PUBLIC, "--before", "8"], EXAMPLES["explore"]),
            (GRANT, {"ok": 1}),
            (TEAM, {"ok": True, "extra": "sensitive"}),
        ):
            with self.subTest(args=args):
                result = self.invoke(args, response, machine=True, exit_code=3)
                self.assertEqual(
                    json.loads(result.stderr.splitlines()[-1])["code"], "invalid_response"
                )
                self.assertNotIn("sensitive", result.stderr)
                self.assertNotIn(EXAMPLES["created_token"]["token"], result.stderr)

    def test_access_boundary_and_audit_text(self):
        page = EXAMPLES["access"]
        members = [dict(user=f"a{i:03}", role="reader") for i in range(1000)]
        response = dict(page, members=members, next="a999")
        self.assertEqual(json.loads(self.invoke(ACCESS, response, machine=True).stdout), response)
        self.invoke([*ACCESS, "--after", "a999"], page)
        token = dict(EXAMPLES["tokens"]["items"][0], scope="write")
        self.assertIn("write", self.invoke(TOKENS, dict(items=[token], next=None)).stdout)
        value = "arbitrary / action\x1b]52;bad\x07\r\u202e\nfake"
        event = dict(EXAMPLES["audit"]["items"][0], action=value, subject="🦋" * 200)
        response = dict(items=[event], next=None)
        output = self.invoke(AUDIT, response).stdout
        self.assertIn("arbitrary / action", output)
        for char in ("\x1b", "\x07", "\r", "\u202e", "\nfake"):
            self.assertNotIn(char, output)
        self.assertEqual(json.loads(self.invoke(AUDIT, response, machine=True).stdout), response)

    def test_default_http_port_can_be_omitted_from_clone_urls(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp_response import repository
        from argparse import Namespace

        row = {**OWNER, "clone_url": "http://127.0.0.1/git/lab/relay.git"}
        args = Namespace(action="repo_show", anonymous=False)
        self.assertTrue(repository(row, args, "http://127.0.0.1:80"))
        self.assertFalse(repository(row, args, "http://127.0.0.1:8000"))

    def test_origin_normalization_without_contacting_remote_hosts(self):
        with patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            from gp import UsageError, configured_origin

        longest = ".".join(["a" * 63] * 3 + ["1" * 61])
        for authority, expected in (
            ("Localhost", "localhost"),
            ("Git.Example:443", "git.example"),
            ("Git-1.Example:1", "git-1.example:1"),
            ("a:65535", "a:65535"),
            (longest, longest),
        ):
            with patch.dict(
                os.environ, {"GIT_PLATFORM_HTTPS_ORIGIN": "https://" + authority}, clear=True
            ):
                self.assertEqual(configured_origin(), "https://" + expected)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(configured_origin(), "http://127.0.0.1:8000")
        for literal in ("0x7f.1", "0x7f000001"):
            with patch.dict(
                os.environ, {"GIT_PLATFORM_HTTPS_ORIGIN": "https://" + literal}, clear=True
            ):
                with self.assertRaises(UsageError):
                    configured_origin()

    def test_https_requires_explicit_opt_in_and_strict_origin(self):
        for url in (self.origin, ""):
            self.invoke(
                SHOW,
                exit_code=2,
                GIT_PLATFORM_URL=url,
                GIT_PLATFORM_HTTPS_ORIGIN="https://localhost",
            )
        for origin in (
            "",
            "http://localhost",
            "https://",
            "https://localhost/",
            "https://localhost#",
            "https://localhost?",
            "https://localhost:0",
            "https://localhost:01",
            "https://localhost:65536",
            "https://localhost:",
            "https://localhost:８",
            "https://user@localhost",
            "https://localhost/path",
            "https://localhost.",
            "https://127.0.0.1",
            "https://[::1]",
            "https://123.4",
            "https://123",
            "https://-localhost",
            "https://localhost-",
            "https://lo_cal",
            "https://a..b",
            "https://.localhost",
            "https://lócal",
            "https://localhost\n",
            " https://localhost",
            "https://" + "a" * 64,
            "https://" + ".".join(["a" * 63] * 3 + ["a" * 62]),
        ):
            with self.subTest(origin=origin):
                result = self.invoke(
                    SHOW, exit_code=2, GIT_PLATFORM_URL=None, GIT_PLATFORM_HTTPS_ORIGIN=origin
                )
                self.assertIn("GIT_PLATFORM_HTTPS_ORIGIN", result.stderr)
                self.assertNotIn("user@", result.stderr)


class TLSCase(LoopbackCase):
    hostname = "localhost"

    @classmethod
    def configure(cls):
        folder = cls.enterClassContext(tempfile.TemporaryDirectory())
        cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                f"subjectAltName=DNS:{cls.hostname}",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.origin = f"https://localhost:{cls.server.server_port}"
        cls.environment = {
            "GIT_PLATFORM_HTTPS_ORIGIN": f"https://LocalHost:{cls.server.server_port}",
            "SSL_CERT_FILE": str(cert),
        }


class TrustedOriginTests(TLSCase):
    def test_verified_https_origin_uses_canonical_host(self):
        repo = dict(OWNER, clone_url=self.origin + "/git/lab/relay.git")
        self.assertEqual(json.loads(self.invoke(SHOW, repo, machine=True).stdout), repo)
        headers = self.server.calls[0][3]
        self.assertEqual(headers["Host"], self.origin.removeprefix("https://"))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.invoke(PUBLIC, dict(items=[], next=None))
        self.assertNotIn("Authorization", self.server.calls[0][3])
        self.invoke(SHOW, OWNER, exit_code=3)
        self.invoke(SHOW, dict(repo, clone_url="https://localhost/git/lab/relay.git"), exit_code=3)

    def test_no_redirect_or_plaintext_fallback(self):
        for args, status in ((SHOW, 302), (GRANT, 307)):
            result = self.invoke(args, status=status, exit_code=1)
            self.assertIn("redirect", result.stderr)
        result = self.invoke(SHOW, SSL_CERT_FILE=None, exit_code=3, calls=0)
        self.assertIn("SSLCertVerificationError", result.stderr)


class WrongHostTests(TLSCase):
    hostname = "wrong.invalid"

    def test_hostname_mismatch_rejected_even_for_trusted_certificate(self):
        result = self.invoke(SHOW, exit_code=3, calls=0)
        self.assertIn("SSLCertVerificationError", result.stderr)
