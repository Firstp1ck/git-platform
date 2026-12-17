import copy
import hashlib
import json
import tempfile
import uuid
from pathlib import Path

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
NATIVE = json.loads((FIXTURES / "runs.json").read_text())
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
REQUEST = EXAMPLES["dispatch_request"]
RECEIPT = EXAMPLES["dispatched"]
COMMIT = REQUEST["ref"]
REQUEST_ID = REQUEST["request_id"]
ROUTE = REPOS + "/7/actions/20/dispatch"
DISPATCH = ["actions", "workflow", "dispatch", "7", "20", "--oid", COMMIT]
SECRET = "do-not-print-7f1c"
EVIL = "\x1b[2J\r\u009b\u202e\u2028"


def receipt(**fields):
    reply = copy.deepcopy(RECEIPT)
    attempt = fields.pop("attempt", {})
    reply.update(fields)
    if attempt:
        reply["latest_attempt"].update(attempt)
    return reply


class ActionsDispatch(LoopbackCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def inputs_file(self, content, name="inputs.json"):
        path = self.folder / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return str(path), hashlib.sha256(path.read_bytes()).hexdigest()

    def typed(self):
        return self.inputs_file(json.dumps(REQUEST["inputs"]))

    def test_sends_exact_pinned_body_with_typed_inputs_and_example_receipt(self):
        path, digest = self.typed()
        args = [*DISPATCH, "--inputs-file", path]
        result = self.invoke(args, RECEIPT)
        method, url, params, headers, body = self.server.calls[0]
        self.assertEqual((method, url, params), ("POST", ROUTE, {}))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(body.keys(), {"ref", "inputs", "request_id"})
        self.assertEqual(uuid.UUID(body["request_id"]).version, 4)
        self.assertEqual(dict(body, request_id=REQUEST_ID), REQUEST)
        # False, zero-like values, empty strings and fractions keep their JSON types.
        sent = body["inputs"]
        self.assertIs(sent["verbose"], False)
        self.assertEqual((sent["greeting"], type(sent["ratio"])), ("", float))
        self.assertNotIn(digest, json.dumps(body))
        notice = result.stderr.splitlines()
        self.assertIn("Dispatch Actions policy 20 at commit " + COMMIT, notice[0])
        self.assertIn("a reviewed inputs file", notice[0])
        self.assertEqual(notice[1:], ["SHA-256: " + digest, "Request ID: " + body["request_id"]])
        for part in (
            f"Dispatched run 51 (#3): .github/workflows/dispatch.yml at commit {COMMIT}.",
            "Policy 20 version 1  attempt 1  admission 9  manual by alex",
            "Recorded status waiting (queued)",
            "Inputs 5: greeting, level, note, ratio, verbose",
            "Jobs none created yet",
            "This receipt records admission.",
        ):
            self.assertIn(part, result.stdout)

        machine = self.invoke(
            [*args, "--request-id", REQUEST_ID, "--sha256", digest], RECEIPT, machine=True
        )
        self.assertEqual(json.loads(machine.stdout), RECEIPT)
        self.assertEqual(
            json.loads(machine.stderr),
            {
                "request_id": REQUEST_ID,
                "sha256": digest,
                "warning": json.loads(machine.stderr)["warning"],
            },
        )
        self.assertEqual(self.server.calls[0][-1], REQUEST)

    def test_without_a_file_sends_an_empty_object_and_no_digest(self):
        reply = receipt(attempt=dict(inputs={}))
        result = self.invoke(DISPATCH, reply)
        body = self.server.calls[0][-1]
        self.assertEqual(body["inputs"], {})
        self.assertEqual(body["ref"], COMMIT)
        self.assertNotIn("SHA-256", result.stderr)
        self.assertIn("with no inputs", result.stderr)
        self.assertIn("Inputs none", result.stdout)
        machine = self.invoke([*DISPATCH, "--request-id", REQUEST_ID], reply, machine=True)
        self.assertEqual(json.loads(machine.stderr).keys(), {"request_id", "warning"})
        self.assertEqual(self.server.calls[0][-1]["request_id"], REQUEST_ID)
        # Inputs the server added from declared defaults are allowed; sent ones must be kept.
        self.invoke(DISPATCH, RECEIPT)

    def test_lost_response_is_retried_explicitly_with_uuid_and_digest(self):
        path, digest = self.typed()
        args = [*DISPATCH, "--inputs-file", path]
        lost = self.invoke(args, status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, lost.stderr.splitlines())
        request_id = notice["request_id"]
        self.assertEqual(notice["sha256"], digest)
        self.assertIn(f"--request-id {request_id} --sha256 {digest}", error["detail"])
        self.assertIn("Keep the original inputs file bytes.", error["detail"])
        self.assertIn("A new request ID can start a second run.", error["detail"])
        self.assertEqual(error["request_id"], request_id)
        first = self.server.calls[0][-1]

        replay = self.invoke([*args, "--request-id", request_id, "--sha256", digest], RECEIPT)
        self.assertEqual(self.server.calls[0][-1], first)
        self.assertIn("Dispatched run 51", replay.stdout)

        human = self.invoke(DISPATCH, status=None, exit_code=3)
        self.assertIn(
            "Outcome unknown. Retry the identical command with --request-id", human.stderr
        )
        self.assertIn("Use the same server, account, policy and commit.", human.stderr)
        self.assertNotIn("--sha256", human.stderr)

    def test_digest_and_request_id_rules_fail_before_sending(self):
        path, digest = self.typed()
        for args, message in (
            (
                [*DISPATCH, "--inputs-file", path, "--request-id", REQUEST_ID],
                "A dispatch retry with --inputs-file and --request-id requires the original",
            ),
            (
                [
                    *DISPATCH,
                    "--inputs-file",
                    path,
                    "--request-id",
                    REQUEST_ID,
                    "--sha256",
                    "0" * 64,
                ],
                "differs from --sha256",
            ),
            (
                [*DISPATCH, "--inputs-file", path, "--sha256", digest.upper()],
                "differs from --sha256",
            ),
            ([*DISPATCH, "--sha256", digest], "--sha256 identifies an inputs file"),
            ([*DISPATCH, "--request-id", REQUEST_ID, "--sha256", digest], "Add --inputs-file"),
        ):
            with self.subTest(args=args[7:]):
                result = self.invoke(args, exit_code=2)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Request ID", result.stderr)
        # Bytes changed after the first attempt: the retry fails locally.
        changed = dict(REQUEST["inputs"], greeting=" ")
        Path(path).write_text(json.dumps(changed))
        self.invoke(
            [*DISPATCH, "--inputs-file", path, "--request-id", REQUEST_ID, "--sha256", digest],
            exit_code=2,
        )
        for bad in (REQUEST_ID.upper(), REQUEST_ID.replace("-", ""), "x"):
            self.invoke([*DISPATCH, "--request-id", bad], exit_code=2)

    def test_invalid_inputs_files_fail_locally_without_echoing_values(self):
        long_text = json.dumps({"note": SECRET + "x" * (1024 * 1024)})
        link = self.folder / "link.json"
        target, _ = self.inputs_file('{"note": "ok"}', "target.json")
        link.symlink_to(target)
        fifo = self.folder / "fifo"
        import os

        os.mkfifo(fifo)
        cases = [
            '{"note": null}',
            f'["{SECRET}"]',
            f'"{SECRET}"',
            f'{{"note": ["{SECRET}"]}}',
            f'{{"note": {{"a": "{SECRET}"}}}}',
            f'{{"note": "{SECRET}", "note": "{SECRET}"}}',
            '{"ratio": NaN}',
            '{"ratio": Infinity}',
            '{"ratio": -Infinity}',
            '{"ratio": 1e400}',
            '{"ratio": 9007199254740992}',
            '{"ratio": -12345678901234567890}',
            f'{{"note": "{SECRET}\\u0000"}}',
            f'{{"note": "{SECRET}\\ud800"}}',
            f'{{"\\udc00": "{SECRET}"}}',
            f'{{"": "{SECRET}"}}',
            f'{{"note": "{SECRET}"',
            b'{"note": "\xff' + SECRET.encode() + b'"}',
            b"\xef\xbb\xbf" + f'{{"note": "{SECRET}"}}'.encode(),
            long_text,
            "",
        ]
        for content in cases:
            with self.subTest(content=str(content)[:60]):
                path, _ = self.inputs_file(content)
                for machine in (False, True):
                    result = self.invoke(
                        [*DISPATCH, "--inputs-file", path], exit_code=2, machine=machine
                    )
                    self.assertNotIn(SECRET, result.stderr)
                    self.assertNotIn("Request ID", result.stderr)
        for content, message in (
            ('{"note": null}', "null, arrays and objects are refused"),
            ('{"ratio": 9007199254740992}', "is out of range"),
            ('{"note": "\\u0000"}', "contains NUL or an unpaired surrogate"),
            ('{"a": 1, "a": 2}', "one object with unique names"),
        ):
            with self.subTest(message=message):
                path, _ = self.inputs_file(content)
                result = self.invoke([*DISPATCH, "--inputs-file", path], exit_code=2)
                self.assertIn(message, result.stderr)
        for path in (str(link), str(fifo), str(self.folder), str(self.folder / "absent.json")):
            with self.subTest(path=path):
                self.invoke([*DISPATCH, "--inputs-file", path], exit_code=2)
        # Exactly representable large integers and tiny fractions are kept.
        path, _ = self.inputs_file('{"ratio": 9007199254740991, "other": 1e-300}')
        reply = receipt(
            attempt=dict(
                inputs=dict(
                    RECEIPT["latest_attempt"]["inputs"], ratio=9007199254740991, other=1e-300
                )
            )
        )
        self.invoke([*DISPATCH, "--inputs-file", path], reply)
        self.assertEqual(
            self.server.calls[0][-1]["inputs"], {"ratio": 9007199254740991, "other": 1e-300}
        )

    def test_values_stay_out_of_terminal_output_and_text_is_inert(self):
        path, _ = self.inputs_file(json.dumps({f"name{EVIL}": SECRET}))
        reply = receipt(
            path=f".github/workflows/d{EVIL}.yml",
            reason=f"queued{EVIL}",
            attempt=dict(inputs={f"name{EVIL}": SECRET}, reason=f"queued{EVIL}"),
        )
        reply["attempts"][0]["reason"] = f"queued{EVIL}"
        result = self.invoke([*DISPATCH, "--inputs-file", path], reply)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertTrue(all(c.isprintable() or c == "\n" for c in result.stdout), result.stdout)
        self.assertIn("d\\x1b[2J\\r\\x9b\\u202e\\u2028.yml", result.stdout)
        self.assertIn("Inputs 1: name\\x1b[2J", result.stdout)
        machine = self.invoke([*DISPATCH, "--inputs-file", path], reply, machine=True)
        self.assertEqual(json.loads(machine.stdout), reply)
        self.assertNotIn(SECRET, machine.stderr)
        # Refusals and lost responses do not repeat the values either.
        for status, error in ((400, EXAMPLES["input_type"]), (None, None), (500, b"<html>")):
            with self.subTest(status=status):
                failed = self.invoke(
                    [*DISPATCH, "--inputs-file", path],
                    error,
                    status=status,
                    exit_code=3 if status is None else 1,
                )
                self.assertNotIn(SECRET, failed.stderr)

    def test_admission_can_be_recorded_in_any_state_with_or_without_jobs(self):
        job = {
            "id": 70,
            "call_path": ".",
            "job_id": f"build{EVIL}",
            "name": "build",
            "matrix_key": "",
            "reused_from": None,
            "runner_label": "ubuntu-latest",
            "job_digest": "c" * 64,
            "status": "skipped",
            "conclusion": "skipped",
            "reason": "condition_false",
            "cancel_requested": False,
            "created_at": "2026-12-17T11:00:00.130Z",
            "started_at": None,
            "finished_at": "2026-12-17T11:00:00.131Z",
            "published_at": None,
            "log_expires_at": None,
            "logs_available": False,
            "logs_expired": False,
            "claim_generation": 0,
            "cleanup_verified": False,
            "steps": [],
        }
        reply = receipt(
            status="succeeded",
            reason="",
            attempt=dict(status="succeeded", reason="", jobs=[job], inputs={}),
        )
        reply["attempts"][0].update(status="succeeded", reason="")
        out = self.invoke(DISPATCH, reply).stdout
        self.assertIn("Recorded status succeeded\n", out)
        self.assertIn(
            "  build\\x1b[2J\\r\\x9b\\u202e\\u2028  skipped  skipped  (condition_false)", out
        )
        self.assertEqual(json.loads(self.invoke(DISPATCH, reply, machine=True).stdout), reply)
        many = copy.deepcopy(reply)
        many["latest_attempt"]["jobs"] = [dict(job, id=100 + n) for n in range(25)]
        out = self.invoke(DISPATCH, many).stdout
        self.assertIn("Jobs 25", out)
        self.assertIn("  5 more; see gp --json", out)

    def test_many_defaults_are_complete_in_json_and_checked_beyond_the_display_limit(self):
        inputs = {f"opt{i:04}": "ok" for i in range(1025)}
        reply = receipt(attempt=dict(inputs=inputs))
        result = self.invoke(DISPATCH, reply, machine=True)
        self.assertEqual(json.loads(result.stdout), reply)
        inputs["opt1024"] = None
        invalid = self.invoke(DISPATCH, reply, machine=True, exit_code=3)
        self.assertIn("invalid_response", invalid.stderr)

    def test_malformed_or_mismatched_receipts_are_uncertain(self):
        path, digest = self.typed()
        attempt = RECEIPT["latest_attempt"]
        inputs = attempt["inputs"]
        summary = RECEIPT["attempts"][0]
        cases = [
            receipt(id=0),
            receipt(id="51"),
            receipt(path="docs/dispatch.yml"),
            receipt(path=".github/workflows/" + "é" * 120 + ".yml"),
            receipt(source_commit="4" * 40),
            receipt(event_name="push"),
            receipt(attempt_count=2),
            receipt(attempt_count=True),
            receipt(status="running"),
            receipt(status="queued", attempt=dict(status="queued")),
            receipt(reason="other"),
            receipt(created_at="yesterday"),
            receipt(extra=1),
            receipt(latest_attempt=None),
            receipt(attempts=[]),
            receipt(attempts=[summary, summary]),
            receipt(attempts=[dict(summary, id=62)]),
            receipt(attempts=[dict(summary, id=float(summary["id"]))]),
            receipt(attempts=[dict(summary, admission_id=float(summary["admission_id"]))]),
            receipt(attempts=[dict(summary, admission_id=10)]),
            receipt(attempt=dict(policy_id=21)),
            receipt(attempt=dict(policy_id="20")),
            receipt(attempt=dict(policy_id=20.0)),
            receipt(attempt=dict(attempt_number=2)),
            receipt(attempt=dict(trigger_kind="automatic")),
            receipt(attempt=dict(triggering_actor="lab")),
            receipt(attempt=dict(policy_version=0)),
            receipt(attempt=dict(inputs=dict(inputs, verbose=True))),
            receipt(attempt=dict(inputs=dict(inputs, verbose=0))),
            receipt(attempt=dict(inputs=dict(inputs, ratio="0.5"))),
            receipt(attempt=dict(inputs=dict(inputs, greeting=None))),
            receipt(attempt=dict(inputs={k: v for k, v in inputs.items() if k != "level"})),
            receipt(attempt=dict(inputs=dict(inputs, note=[]))),
            receipt(attempt=dict(jobs=[{"id": 1}])),
            receipt(attempt=dict(diagnostics=None)),
            receipt(attempt=dict(extra=True)),
            EXAMPLES["approved"],
            NATIVE["run"],
            [],
            None,
        ]
        for reply in cases:
            with self.subTest(reply=str(reply)[:120]):
                for machine in (False, True):
                    result = self.invoke(
                        [
                            *DISPATCH,
                            "--inputs-file",
                            path,
                            "--request-id",
                            REQUEST_ID,
                            "--sha256",
                            digest,
                        ],
                        reply,
                        machine=machine,
                        exit_code=3,
                    )
                    self.assertIn("invalid_response", result.stderr)
                    self.assertIn("Outcome unknown", result.stderr)
                    self.assertIn(f"--request-id {REQUEST_ID} --sha256 {digest}", result.stderr)
        self.invoke(DISPATCH, b"not json", exit_code=3)
        for status in (201, 202):
            self.invoke(DISPATCH, RECEIPT, status=status, exit_code=3)

    def test_string_inputs_may_be_normalized_by_declared_type(self):
        path, _ = self.inputs_file('{"verbose": "TRUE", "ratio": "2.0", "level": "high"}')
        saved = dict(RECEIPT["latest_attempt"]["inputs"], verbose=True, ratio=2, level="high")
        self.invoke([*DISPATCH, "--inputs-file", path], receipt(attempt=dict(inputs=saved)))
        path_large, _ = self.inputs_file('{"ratio": 1e20}', "large.json")
        whole = dict(RECEIPT["latest_attempt"]["inputs"], ratio=10**20)
        self.invoke([*DISPATCH, "--inputs-file", path_large], receipt(attempt=dict(inputs=whole)))
        self.assertEqual(self.server.calls[0][-1]["inputs"], {"ratio": 1e20})
        for wrong in (dict(saved, verbose=False), dict(saved, ratio=3), dict(saved, level="low")):
            with self.subTest(wrong=wrong):
                self.invoke(
                    [*DISPATCH, "--inputs-file", path],
                    receipt(attempt=dict(inputs=wrong)),
                    exit_code=3,
                )

    def test_refusals_add_dispatch_guidance_without_retrying(self):
        workflow = "gp actions workflow"
        for key, status, part in (
            ("execution_disabled", 409, "gp actions manifest"),
            ("pool_unavailable", 409, "No eligible runner pool"),
            ("input_type", 400, f"{workflow} show 7 20"),
            ("input_unknown", 400, "workflow_dispatch inputs"),
            ("approval_mismatch", 409, f"{workflow} validate 7 PATH --ref {COMMIT}"),
            ("policy_changed", 409, f"{workflow} list 7"),
            ("policy_disabled", 409, f"{workflow} history 7 20"),
            ("request_id_conflict", 409, "omit --request-id for a new run"),
            ("forbidden", 403, "needs write access"),
            ("not_found", 404, "An older server may not support Actions dispatch"),
        ):
            with self.subTest(key=key):
                reply = EXAMPLES[key]
                result = self.invoke(DISPATCH, reply, status=status, exit_code=1)
                self.assertIn(part, result.stderr)
                self.assertNotIn("Outcome unknown", result.stderr)
                machine = self.invoke(DISPATCH, reply, status=status, machine=True, exit_code=1)
                error = json.loads(machine.stderr.splitlines()[-1])
                self.assertEqual(
                    (error["code"], error["detail"], error["status"]),
                    (reply["code"], reply["detail"], status),
                )
        for status, reply in (
            (500, b"<html>"),
            (503, dict(code="service_unavailable", detail="Busy.")),
            (404, b""),
        ):
            with self.subTest(status=status):
                result = self.invoke(DISPATCH, reply, status=status, exit_code=1)
                self.assertIn("Outcome unknown", result.stderr)
        self.assertIn("redirect", self.invoke(DISPATCH, {}, status=302, exit_code=1).stderr)

    def test_named_account_is_verified_kept_and_matched_to_the_actor(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        mine = receipt(attempt=dict(actor="lab", triggering_actor="lab"))
        result = self.invoke(
            ["--account", "WORK", *DISPATCH], IDENTITY, followups=[(200, mine)], calls=2, **env
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertEqual(self.server.calls[1][1], ROUTE)
        self.assertIn("manual by lab", result.stdout)
        other = self.invoke(
            ["--account", "WORK", *DISPATCH],
            IDENTITY,
            followups=[(200, RECEIPT)],
            calls=2,
            exit_code=3,
            **env,
        )
        self.assertIn("invalid_response", other.stderr)
        self.assertIn("Keep --account WORK and GIT_PLATFORM_TOKEN_WORK.", other.stderr)
        lost = self.invoke(
            ["--account", "WORK", *DISPATCH],
            IDENTITY,
            followups=[(None, {})],
            calls=2,
            exit_code=3,
            **env,
        )
        self.assertIn("Keep --account WORK", lost.stderr)
        denied = self.invoke(
            ["--account", "WORK", *DISPATCH],
            IDENTITY,
            followups=[(409, EXAMPLES["policy_changed"])],
            calls=2,
            exit_code=1,
            **env,
        )
        self.assertIn("gp --account WORK actions workflow list 7", denied.stderr)

    def test_anonymous_and_dedicated_credentials_are_refused_locally(self):
        self.assertIn(
            "--anonymous is only available for public reads",
            self.invoke(["--anonymous", *DISPATCH], exit_code=2).stderr,
        )
        for token, message in (
            ("run_" + "a" * 43, "dispatch token can only be used with workflow dispatch"),
            ("pkg_" + "a" * 43, "package token can only be used with package commands"),
        ):
            with self.subTest(token=token[:4]):
                result = self.invoke(DISPATCH, exit_code=2, GIT_PLATFORM_TOKEN=token)
                self.assertIn(message, result.stderr)
                self.assertNotIn(token, result.stderr)

    def test_arguments_are_strict_and_native_dispatch_is_separate(self):
        for args in (
            DISPATCH[:5],
            [*DISPATCH[:5], "--oid", ("ab" * 20).upper()],
            [*DISPATCH[:5], "--oid", "main"],
            [*DISPATCH[:5], "--oid", "5" * 39],
            [*DISPATCH[:5], "--oid", "5" * 64],
            ["actions", "workflow", "dispatch", "7", "0", "--oid", COMMIT],
            ["actions", "workflow", "dispatch", "7", "--oid", COMMIT],
            [*DISPATCH, "--ref", "main"],
            [*DISPATCH, "--inputs", "{}"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        # Native workflow dispatch keeps its own route and response check, with no fallback.
        self.invoke(["workflow", "dispatch", "7", "8", "--oid", COMMIT], RECEIPT, exit_code=3)
        self.assertEqual(self.server.calls[0][1], REPOS + "/7/automation/workflows/8/dispatch")
        self.invoke(DISPATCH, NATIVE["run"], exit_code=3)
        self.assertEqual(self.server.calls[0][1], ROUTE)
