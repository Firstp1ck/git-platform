import hashlib
import json
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from test_gp import FIXTURES, REPOS, TOKEN, Handler, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
ROOT = REPOS + "/7/actions"
ENV = ["--environment", "proDUCTION"]
LIST = ["actions", "variable", "list", "7"]
SHOW = ["actions", "variable", "show", "7", "tArget"]
SET = ["actions", "variable", "set", "7", "tArget"]
DELETE = ["actions", "variable", "delete", "7", "tArget"]
DETAIL = EXAMPLES["variable_show"]
SCOPES = (
    ("variable", [], ROOT + "/variables"),
    ("environment_variable", ENV, ROOT + "/environments/proDUCTION/variables"),
)


class ActionsVariables(LoopbackCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(self.home) / "config"
        self.file.write_bytes(DETAIL["value"].encode())
        self.put = [*SET, "--file", str(self.file), "--version"]

    def check_request(self, path, body=None):
        verb, target, query, headers, sent = self.server.calls[-1]
        self.assertEqual((verb, target, query, sent), ("POST" if body else "GET", path, {}, body))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_members_read_metadata_and_one_exact_value(self):
        for prefix, options, path in SCOPES:
            for args, suffix, key in ((LIST, "", "_list"), (SHOW, "/tArget", "_show")):
                reply = EXAMPLES[prefix + key]
                result = self.invoke(args + options, reply, machine=True)
                self.assertEqual(json.loads(result.stdout), reply)
                self.check_request(path + suffix)
                text = self.invoke(args + options, reply).stdout
                for part in ("TARGET", "bytes", "lab", "version", DETAIL["updated_at"]):
                    self.assertIn(part, text)
                if options:
                    self.assertIn("Production", text)
                if args == SHOW:
                    self.assertIn(json.dumps(reply["value"]), text)
            empty = dict(EXAMPLES[prefix + "_list"], items=[])
            self.assertIn("No variables", self.invoke(LIST + options, empty).stdout)

        value = '  "\t\x1b[2J\u202e\r\n'
        reply = dict(DETAIL, value=value, size=len(value.encode()))
        self.assertIn(json.dumps(value), self.invoke(SHOW, reply).stdout)

    def test_explicit_replays_preserve_case_and_send_only_the_original_body(self):
        for prefix, options, path in SCOPES:
            for op, receipt in (("set", "set"), ("delete", "deleted")):
                body = EXAMPLES[f"{prefix}_{op}_request"]
                reply = EXAMPLES[f"{prefix}_{receipt}"]
                if op == "set":
                    raw = body["value"].encode()
                    self.file.write_bytes(raw)
                    digest = hashlib.sha256(raw).hexdigest()
                    args = [*self.put, body["version"], "--sha256", digest]
                else:
                    args = [*DELETE, "--version", body["version"], "--confirm"]
                args.extend([*options, "--request-id", body["request_id"]])
                result = self.invoke(args, reply, machine=True)
                self.check_request(path + "/tArget" + ("/delete" if op == "delete" else ""), body)
                self.assertEqual(json.loads(result.stdout), reply)
                notice = json.loads(result.stderr)
                self.assertEqual(notice["request_id"], body["request_id"])
                if options:
                    self.assertIn("waiting for approval", notice["warning"])
                if op == "set":
                    self.assertEqual(notice["sha256"], digest)
                result = self.invoke(args, reply)
                self.assertIn("Receipt", result.stdout)
                self.assertNotIn("north", result.stdout + result.stderr)
                self.assertNotIn("Zürich", result.stdout + result.stderr)

    def test_lost_response_and_changed_file(self):
        result = self.invoke([*self.put, "2"], status=None, machine=True, exit_code=3)
        notice, error = map(json.loads, result.stderr.splitlines())
        request_id = notice["request_id"]
        self.assertEqual(uuid.UUID(request_id).version, 4)
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.assertEqual(notice["sha256"], digest)
        for part in ("--request-id " + request_id, "--sha256 " + digest, "case", "version"):
            self.assertIn(part, error["detail"])
        retry = [*self.put, "2", "--request-id", request_id]
        self.invoke(retry, exit_code=2)
        retry += ["--sha256", digest]
        self.invoke(retry, {"name": "TARGET", "version": 9})
        self.file.write_bytes(b"  north\n")
        self.invoke(retry, exit_code=2)
        result = self.invoke([*DELETE, "--confirm", "--version", "2"], status=None, exit_code=3)
        self.assertIn("--request-id", result.stderr)
        self.assertIn("case", result.stderr)

    def test_file_and_version_boundaries(self):
        for raw in (b"", b"\xff", b"a\0b", b"x" * 49153):
            self.file.write_bytes(raw)
            self.invoke([*self.put, "0"], exit_code=2)
        raw = "ü".encode() * 24576
        self.file.write_bytes(raw)
        for options, version in (([], 9999999999), (ENV, 10**18)):
            reply = dict(EXAMPLES["environment_variable_set" if options else "variable_set"])
            reply["version"] = version + 2
            self.invoke([*self.put, str(version), *options], reply)
            self.assertEqual(self.server.calls[-1][-1]["value"].encode(), raw)
        detail = dict(DETAIL, value=raw.decode(), size=len(raw))
        self.assertEqual(json.loads(self.invoke(SHOW, detail, machine=True).stdout), detail)
        link = self.file.with_suffix(".link")
        link.symlink_to(self.file)
        self.invoke([*SET, "--file", str(link), "--version", "0"], exit_code=2)

    def test_local_refusals(self):
        delete = [*DELETE, "--version", "2"]
        for args in (
            delete,
            [*delete, "--conf"],
            [*delete, "--confirm=false"],
            [*delete, "--confirm", "--confirm"],
            [*DELETE, "--confirm", "--version", "0"],
            [*SET, "--version", "0"],
            [*self.put, "0", *ENV],
            [*self.put, "01"],
            [*self.put, "1" * 11],
            [*self.put, "1" * 20, *ENV],
            [*self.put, "0", "--value", "privatevalue"],
            [*self.put, "0", "privatevalue"],
            [*self.put, "0", "--version", "1"],
            ["--anonymous", *SHOW],
        ):
            result = self.invoke(args, exit_code=2)
            self.assertNotIn("privatevalue", result.stderr)
        for name in ("1X", "gitHub_X", "a-b", "a" * 129, "ü", ""):
            self.invoke([*SHOW[:-1], name], exit_code=2)
        for env in ("", "...", "a/b", "a?", "a#", "a" * 256, "ü"):
            self.invoke([*LIST, "--environment", env], exit_code=2)
        self.invoke(LIST, GIT_PLATFORM_TOKEN=None, HOME=self.home, exit_code=2)

    def test_invalid_reads_never_print_partial_results(self):
        row = EXAMPLES["variable_list"]["items"][0]
        for change in (
            {"size": True},
            {"size": 49153},
            {"version": False},
            {"version": 0},
            {"name": "lower"},
            {"name": "GITHUB_X"},
            {"value": "unexpected"},
            {"updated_at": "bad"},
            {"updated_by": "x\n"},
            {"name": "FIRST"},
        ):
            self.invoke(
                LIST, {"items": [dict(row, name="FIRST"), dict(row, **change)]}, exit_code=3
            )
        for reply in (
            dict(DETAIL, name="OTHER"),
            dict(DETAIL, size=8),
            dict(DETAIL, value="x\0", size=2),
            dict(DETAIL, value="\ud800", size=1),
            dict(DETAIL, size=49153, value="x" * 49153),
            EXAMPLES["environment_variable_show"],
        ):
            self.invoke(SHOW, reply, machine=True, exit_code=3)
        self.invoke(SHOW + ENV, DETAIL, exit_code=3)
        self.invoke(SHOW, b'{"name":"TARGET","name":"TARGET"}', exit_code=3)
        self.invoke(SHOW, DETAIL, missing=1, exit_code=3)
        scoped = EXAMPLES["environment_variable_list"]
        self.invoke(LIST + ENV, dict(scoped, environment="Other"), exit_code=3)
        self.invoke(LIST + ENV, dict(scoped, items=[row]), exit_code=3)

    def test_invalid_receipts_and_errors_do_not_reflect_values(self):
        for args, reply in (
            ([*self.put, "2"], {"name": "TARGET", "version": 2}),
            ([*self.put, "0"], {"name": "TARGET", "version": True}),
            ([*self.put, "0"], dict(EXAMPLES["variable_set"], value="north")),
            ([*self.put, "0"], EXAMPLES["environment_variable_set"]),
            ([*self.put, "1", *ENV], EXAMPLES["variable_set"]),
            ([*DELETE, "--version", "2", "--confirm"], {"name": "TARGET", "deleted": 1}),
            ([*DELETE, "--version", "2", "--confirm"], {"name": "OTHER", "deleted": True}),
            (
                [*DELETE, "--version", "5", "--confirm", *ENV],
                EXAMPLES["environment_variable_deleted"],
            ),
        ):
            result = self.invoke(args, reply, machine=True, exit_code=3)
            self.assertIn("Outcome unknown", result.stderr)
            self.assertNotIn("north", result.stderr)
        for status, code, hint in (
            (403, "forbidden", "administrators"),
            (404, "not_found", "Older"),
            (409, "actions_environment_conflict", "environment version"),
            (409, "request_id_conflict", "case"),
            (500, "north", "Outcome unknown"),
        ):
            result = self.invoke(
                [*self.put, "1", *ENV],
                {"code": code, "detail": "north"},
                status=status,
                exit_code=1,
            )
            self.assertIn(hint, result.stderr)
            self.assertNotIn("north", result.stderr)

        result = self.invoke(
            [*self.put, "0"],
            {"code": "north", "detail": "north"},
            status=409,
            machine=True,
            exit_code=1,
        )
        self.assertNotIn("north", result.stderr)
        self.assertIn("Outcome unknown", result.stderr)
        self.invoke([*self.put, "0"], status=307, exit_code=1)

    def test_named_account_checks_and_disconnected_read(self):
        identity = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
        env = {"HOME": self.home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", identity["user"], "--origin", self.origin],
            identity,
            **env,
        )
        account = ["--account", "WORK"]
        self.invoke(
            [*account, *self.put, "0"], dict(identity, user="other"), calls=1, exit_code=2, **env
        )
        self.check_request("/api/v1/account/identity")

        class KeepAlive(Handler):
            protocol_version = "HTTP/1.1"

        def disconnect(handler, status):
            handler.close_connection = True

        with patch.object(self.server, "RequestHandlerClass", KeepAlive):
            self.invoke(
                account + SHOW,
                identity,
                followups=[(None, disconnect)],
                calls=2,
                exit_code=3,
                **env,
            )
            self.check_request(ROOT + "/variables/tArget")
