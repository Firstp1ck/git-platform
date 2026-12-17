import copy
import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
NATIVE = json.loads((FIXTURES / "runs.json").read_text())
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
CANCELLING = EXAMPLES["run_cancelling"]
FAILED = EXAMPLES["run_reran_failed"]
SELECTED = EXAMPLES["run_reran_jobs"]
FULL = EXAMPLES["run_reran_full"]
RUN = REPOS + "/7/actions/runs/51"
CANCEL = ["actions", "run", "cancel", "7", "51"]
RERUN = ["actions", "run", "rerun", "7", "51"]
REQUEST_ID = EXAMPLES["rerun_jobs_request"]["request_id"]
# The reused build row in the examples records a step output; summaries must never print it.
OUTPUT_VALUE = "step-output-value-3b9e"
EVIL = "\x1b[2J\r\u009b‮ "
RAW = ("\x1b", "\r", "\u009b", "‮", " ")


def reply(example, **fields):
    data = copy.deepcopy(example)
    attempt = fields.pop("attempt", {})
    data.update(fields)
    data["latest_attempt"].update(attempt)
    for name in ("status", "reason"):
        if name in attempt:
            data[name] = attempt[name]
            data["attempts"][0][name] = attempt[name]
    return data


class ActionsControl(LoopbackCase):
    def post(self, route):
        method, url, params, headers, body = self.server.calls[-1]
        self.assertEqual((method, url, params), ("POST", route, {}))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(uuid.UUID(body["request_id"]).version, 4)
        return body

    def notice(self, stderr):
        lines = stderr.splitlines()
        self.assertTrue(lines[-1].startswith("Request ID: "), stderr)
        return lines[-1].removeprefix("Request ID: ")

    def test_cancel_sends_only_a_request_id_and_never_claims_work_stopped(self):
        result = self.invoke(CANCEL, CANCELLING)
        body = self.post(RUN + "/cancel")
        self.assertEqual(body.keys(), {"request_id"})
        self.assertEqual(
            dict(body, **EXAMPLES["run_cancel_request"]), EXAMPLES["run_cancel_request"]
        )
        self.assertEqual(self.notice(result.stderr), body["request_id"])
        self.assertIn("Request cancellation of Actions run 51 in repository 7.", result.stderr)
        for part in (
            "Cancellation requested for run 51 (#1): .github/workflows/inspect.yml",
            "Attempt 1 of 1  admission 9  recorded status cancelling (cancel_requested)",
            "Jobs 2: 1 cancelling, 1 skipped",
            "1 still stopping or cleaning up after the cancel request.",
            "Cancellation is a request, not proof that work has stopped.",
            "Check current progress with gp actions run show 7 51 and gp actions run jobs 7 51.",
        ):
            self.assertIn(part, result.stdout)
        self.assertNotIn("receipt saved then", result.stdout)

        # The request ID is announced before sending, also as JSON, and replays as given.
        machine = self.invoke([*CANCEL, "--request-id", REQUEST_ID], CANCELLING, machine=True)
        self.assertEqual(json.loads(machine.stdout), CANCELLING)
        notice = json.loads(machine.stderr)
        self.assertEqual(notice.keys(), {"request_id", "warning"})
        self.assertEqual(notice["request_id"], REQUEST_ID)
        self.assertEqual(self.post(RUN + "/cancel"), {"request_id": REQUEST_ID})
        replay = self.invoke([*CANCEL, "--request-id", REQUEST_ID], CANCELLING)
        self.assertIn(
            "A request ID that was used before returns the receipt saved then.", replay.stdout
        )

        # A pending attempt invalidated before launch is a definitive cancellation.
        invalidated = reply(
            CANCELLING,
            attempt=dict(status="invalidated", reason="cancelled_before_permit", jobs=[]),
        )
        result = self.invoke(CANCEL, invalidated)
        self.assertIn("server invalidated it before any job ran", result.stdout)
        self.assertIn("Jobs none recorded in this attempt.", result.stdout)

    def test_rerun_bodies_keep_the_selection_and_its_order(self):
        for args, sent in (
            ([], {}),
            (["--failed"], {"failed": True}),
            (["--job", "test"], {"jobs": ["test"]}),
            (
                ["--job", "test", "--job", "call/build", "--job", "_x-1"],
                {"jobs": ["test", "call/build", "_x-1"]},
            ),
        ):
            with self.subTest(args=args):
                # Every selection accepts a receipt that reused nothing.
                result = self.invoke([*RERUN, *args], FULL)
                body = self.post(RUN + "/rerun")
                self.assertEqual(dict(body, request_id=None), dict(sent, request_id=None))
                self.assertEqual(self.notice(result.stderr), body["request_id"])
        self.assertEqual(
            dict(self.server.calls[0][-1], request_id=REQUEST_ID),
            dict(EXAMPLES["rerun_jobs_request"], jobs=["test", "call/build", "_x-1"]),
        )
        failed = self.invoke([*RERUN, "--failed"], FAILED)
        self.assertEqual(
            dict(self.post(RUN + "/rerun"), **EXAMPLES["rerun_failed_request"]),
            EXAMPLES["rerun_failed_request"],
        )
        for part in (
            "Start a new attempt of Actions run 51 in repository 7 for failed and cancelled jobs",
            "Each new request ID can start another attempt.",
        ):
            self.assertIn(part, failed.stderr)

    def test_rerun_receipt_shows_attempt_reuse_and_progress_without_values(self):
        result = self.invoke([*RERUN, "--job", "test"], SELECTED)
        for part in (
            "Rerun admitted for run 51 (#1): .github/workflows/inspect.yml",
            "Attempt 3 of 3  admission 11  manual, requested by alex  ",
            "Selection: job test, every matrix cell of them and the jobs that depend on them",
            "Recorded status waiting (rerun_queued)",
            "Reused 2 finished rows from earlier attempts:",
            "  105  build  succeeded success  reused from job 104",
            "  106  skipped  skipped skipped  reused from job 102",
            "The scheduler creates the jobs that run again after it",
            "Check current progress with gp actions run show 7 51 and gp actions run jobs 7 51.",
            "Input and step output values are omitted here",
        ):
            self.assertIn(part, result.stdout)
        self.assertNotIn(OUTPUT_VALUE, result.stdout + result.stderr)
        self.assertIn(OUTPUT_VALUE, json.dumps(SELECTED))
        machine = self.invoke([*RERUN, "--job", "test"], SELECTED, machine=True)
        self.assertEqual(json.loads(machine.stdout), SELECTED)
        self.assertEqual(json.loads(machine.stderr).keys(), {"request_id", "warning"})

        failed = self.invoke([*RERUN, "--failed"], FAILED)
        self.assertIn("requested by lab; acts for alex", failed.stdout)
        self.assertIn("Reused 1 finished rows", failed.stdout)
        full = self.invoke(RERUN, FULL)
        self.assertIn("Selection: the whole run", full.stdout)
        self.assertIn("Reused none: every job runs again.", full.stdout)
        self.assertIn("Attempt 4 of 4", full.stdout)

        # Server text is escaped in summaries.
        evil = reply(SELECTED)
        evil["latest_attempt"]["jobs"][0]["matrix_key"] = EVIL
        output = self.invoke([*RERUN, "--job", "test"], evil).stdout
        for character in RAW:
            self.assertNotIn(character, output)

    def test_receipts_for_another_operation_run_or_selection_are_unknown_outcomes(self):
        for args, data in (
            (CANCEL, FAILED),
            (CANCEL, reply(CANCELLING, id=52)),
            (CANCEL, reply(CANCELLING, attempt=dict(status="pending"))),
            (CANCEL, reply(CANCELLING, attempt=dict(status="succeeded", jobs=[]))),
            (CANCEL, reply(CANCELLING, attempt=dict(status="failed", jobs=[]))),
            (CANCEL, reply(CANCELLING, attempt=dict(status="invalidated", reason="rejected"))),
            (RERUN, CANCELLING),
            (RERUN, SELECTED),
            ([*RERUN, "--job", "build"], SELECTED),
            ([*RERUN, "--job", "skipped"], FAILED),
            (
                [*RERUN, "--failed"],
                reply(
                    SELECTED,
                    attempt=dict(
                        jobs=[
                            dict(
                                SELECTED["latest_attempt"]["jobs"][0],
                                status="failed",
                                conclusion="failure",
                            )
                        ]
                    ),
                ),
            ),
            (RERUN, reply(FULL, attempt=dict(status="running", reason="running"))),
            (RERUN, reply(FULL, attempt=dict(trigger_kind="automatic"))),
            (RERUN, EXAMPLES["dispatched"]),
            (RERUN, EXAMPLES["run"]),
            (RERUN, NATIVE["run"]),
            (RERUN, {}),
        ):
            with self.subTest(args=args[2:], data=data.get("id")):
                result = self.invoke(args, data, exit_code=3)
                request_id = self.post(RUN + "/" + args[2])["request_id"]
                self.assertIn("invalid_response", result.stderr)
                self.assertIn("The server may have recorded the request", result.stderr)
                self.assertIn(
                    f"Outcome unknown. Retry the identical command with --request-id {request_id}.",
                    result.stderr,
                )
                self.assertIn(
                    "for a rerun the same --failed or --job options in the same order",
                    result.stderr,
                )
        # A receipt whose job is still unmarked after the cancel is not a cancellation.
        broken = copy.deepcopy(CANCELLING)
        broken["latest_attempt"]["jobs"][0]["cancel_requested"] = False
        self.invoke(CANCEL, broken, exit_code=3)
        self.invoke(RERUN, b"{", exit_code=3)

    def test_lost_reply_is_retried_explicitly_with_the_same_selection(self):
        args = [*RERUN, "--job", "test", "--job", "build"]
        lost = self.invoke(args, status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, lost.stderr.splitlines())
        first = self.post(RUN + "/rerun")
        self.assertEqual(first["jobs"], ["test", "build"])
        self.assertEqual(notice["request_id"], first["request_id"])
        self.assertEqual(error["request_id"], first["request_id"])
        self.assertIn(f"--request-id {first['request_id']}", error["detail"])
        self.assertIn("a new request ID can start another attempt", error["detail"])
        retry = [*args, "--request-id", first["request_id"]]
        self.invoke(retry, reply(SELECTED, attempt=dict(jobs=[])))
        self.assertEqual(self.post(RUN + "/rerun"), first)
        # A server failure or an unstructured refusal is also an unknown outcome.
        for status, data in ((500, {"code": "server_error", "detail": "x"}), (409, b"busy")):
            with self.subTest(status=status):
                result = self.invoke(CANCEL, data, status=status, exit_code=1)
                self.assertIn("Outcome unknown", result.stderr)

    def test_refusals_are_definitive_and_explain_recovery(self):
        cases = (
            (
                CANCEL,
                409,
                EXAMPLES["run_finished"],
                "already finished. Check gp actions run show 7 51",
            ),
            (
                RERUN,
                409,
                {"code": "actions_run_active", "detail": "Wait."},
                "Wait for the current attempt",
            ),
            (
                [*RERUN, "--failed"],
                409,
                {"code": "actions_rerun_nothing_failed", "detail": "None."},
                "No job failed or was cancelled",
            ),
            (
                [*RERUN, "--job", "nope"],
                400,
                EXAMPLES["rerun_unknown_job"],
                "from the job key column of gp actions run jobs 7 51",
            ),
            (
                [*RERUN, "--job", "test"],
                409,
                {"code": "actions_rerun_requires_full", "detail": "Full."},
                "gp never widens a selection itself",
            ),
            (
                [*RERUN, "--job", "test"],
                409,
                EXAMPLES["request_id_conflict"],
                "--job keys in their order",
            ),
            (CANCEL, 403, EXAMPLES["forbidden"], "Cancelling Actions runs needs write access"),
            (RERUN, 403, EXAMPLES["forbidden"], "Rerunning Actions runs needs write access"),
            (CANCEL, 404, EXAMPLES["not_found"], "An older server may not support cancelling"),
            (RERUN, 404, EXAMPLES["repository_not_found"], "gp repo list"),
            (RERUN, 409, EXAMPLES["execution_disabled"], "gp actions manifest"),
            (RERUN, 409, EXAMPLES["approval_mismatch"], "gp actions workflow list 7"),
            (RERUN, 409, EXAMPLES["pool_unavailable"], "Dispatch a new run"),
            (
                RERUN,
                409,
                {"code": "actions_rerun_actor_unauthorized", "detail": "x"},
                "original actor is inactive",
            ),
            (RERUN, 400, {"code": "invalid_input", "detail": "x"}, "older server"),
        )
        for args, status, data, hint in cases:
            with self.subTest(code=data["code"], args=args[2:]):
                result = self.invoke(args, data, status=status, exit_code=1)
                self.assertIn(hint, result.stderr)
                self.assertNotIn("Outcome unknown", result.stderr)
                machine = self.invoke(args, data, status=status, exit_code=1, machine=True)
                error = json.loads(machine.stderr.splitlines()[-1])
                self.assertEqual((error["code"], error["status"]), (data["code"], status))
                self.assertIn("request_id", error)

    def test_named_account_is_verified_and_matched_to_the_rerun_requester(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        account = ["--account", "WORK"]
        mine = self.invoke(
            [*account, *RERUN, "--failed"], IDENTITY, followups=[(200, FAILED)], calls=2, **env
        )
        self.assertEqual(self.server.calls[0][:2], ("GET", "/api/v1/account/identity"))
        self.post(RUN + "/rerun")
        self.assertIn("gp --account WORK actions run show 7 51", mine.stdout)
        # The rerun in the receipt was requested by alex, not the verified account.
        other = self.invoke(
            [*account, *RERUN, "--job", "test"],
            IDENTITY,
            followups=[(200, SELECTED)],
            calls=2,
            exit_code=3,
            **env,
        )
        self.assertIn("Keep --account WORK and GIT_PLATFORM_TOKEN_WORK.", other.stderr)
        # Cancellation records no actor, so any writer's receipt is accepted.
        self.invoke([*account, *CANCEL], IDENTITY, followups=[(200, CANCELLING)], calls=2, **env)
        denied = self.invoke(
            [*account, *CANCEL],
            IDENTITY,
            followups=[(404, EXAMPLES["not_found"])],
            calls=2,
            exit_code=1,
            **env,
        )
        self.assertIn("gp --account WORK actions run list 7", denied.stderr)

    def test_invalid_invocations_fail_before_sending(self):
        for args, message in (
            ([*RERUN, "--failed", "--job", "test"], "Use either --failed or --job KEY, not both."),
            ([*RERUN, "--job", "103"], "looks like a job row ID"),
            ([*RERUN, "--job", ""], "Invalid --job (empty)"),
            ([*RERUN, "--job", "build test"], "Invalid --job build test"),
            ([*RERUN, "--job", "call//build"], "Invalid --job"),
            ([*RERUN, "--job", "/build"], "Invalid --job"),
            ([*RERUN, "--job", "1build"], "Invalid --job"),
            ([*RERUN, "--job", "b" * 129], "at most 128 characters"),
            ([*RERUN, "--job", "test", "--job", "test"], "distinct job key"),
            ([*RERUN, *sum((["--job", f"j{n}"] for n in range(257)), [])], "at most 256 jobs"),
            ([*RERUN, "--job", "build\x1b"], "Invalid --job build\\x1b"),
        ):
            with self.subTest(args=args[5:7]):
                self.assertIn(message, self.invoke(args, exit_code=2).stderr)
        self.invoke([*RERUN, "--job", "b" * 128], FULL)
        self.invoke([*RERUN, *sum((["--job", f"j{n}"] for n in range(256)), [])], FULL)
        for args in (
            ["actions", "run", "cancel", "7"],
            ["actions", "run", "cancel", "7", "0"],
            ["actions", "run", "rerun", "7", "#1"],
            [*CANCEL, "--failed"],
            [*CANCEL, "--job", "build"],
            [*RERUN, "--failed", "--failed"],
            [*RERUN, "--request-id", "not-a-uuid"],
            [*RERUN, "--request-id", REQUEST_ID.upper()],
            [*CANCEL, "52"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        self.assertIn(
            "--anonymous is only available for public reads",
            self.invoke(["--anonymous", *CANCEL], exit_code=2).stderr,
        )
        for token, message in (
            ("run_" + "a" * 43, "dispatch token can only be used with workflow dispatch"),
            ("pkg_" + "a" * 43, "package token can only be used with package commands"),
        ):
            for args in (CANCEL, RERUN):
                with self.subTest(token=token[:4], args=args[2]):
                    result = self.invoke(args, exit_code=2, GIT_PLATFORM_TOKEN=token)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn(token, result.stderr)

    def test_native_run_commands_stay_separate(self):
        for verb, native in (("rerun", NATIVE["accepted"]), ("cancel", NATIVE["ack"])):
            with self.subTest(verb=verb):
                self.invoke(["run", verb, "7", "51"], native)
                self.assertEqual(self.server.calls[0][1], f"{REPOS}/7/automation/runs/51/{verb}")
                # An Actions command never accepts a native receipt and never retries natively.
                self.invoke(["actions", "run", verb, "7", "51"], native, exit_code=3)
                self.assertEqual(self.server.calls[0][1], f"{RUN}/{verb}")
                # A native command refuses an Actions receipt in turn.
                self.invoke(["run", verb, "7", "51"], FULL, exit_code=3)
