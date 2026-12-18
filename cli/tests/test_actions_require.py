import copy
import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
REQUEST = EXAMPLES["require_request"]
QUEUE_REQUEST = EXAMPLES["require_queue_request"]
CLEAR_REQUEST = EXAMPLES["require_clear_request"]
RECEIPT = EXAMPLES["required"]
QUEUE_RECEIPT = EXAMPLES["required_queue"]
CLEARED = EXAMPLES["required_cleared"]
ROUTE = REPOS + "/7/actions/required_jobs"
CI = ".github/workflows/ci.yml"
# Sorts after ci.yml as a tuple but before it as a "path:job" line.
CI_YML = ".github/workflows/ci.yml.yml"
BASE = ["actions", "workflow", "require", "7", "--branch", "main"]
# Given out of order; the CLI sends them sorted.
REPLACE = [
    *BASE,
    "--version",
    "2",
    "--job",
    f"{CI}:test",
    "--job",
    f"{CI}:lint",
    "--queue",
    "false",
]
QUEUE = [
    *BASE,
    "--version",
    "3",
    "--job",
    f"{CI_YML}:test",
    "--job",
    f"{CI}:test",
    "--job",
    f"{CI}:call/build",
    "--queue",
    "true",
]
CLEAR = [*BASE, "--version", "4", "--clear"]


def jobs(*names):
    return [arg for name in names for arg in ("--job", f"{CI}:{name}")]


class ActionsRequire(LoopbackCase):
    def sent(self):
        method, url, params, headers, body = self.server.calls[-1]
        self.assertEqual((method, url, params), ("POST", ROUTE, {}))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(body.keys(), {"branch", "version", "jobs", "queue", "request_id"})
        self.assertEqual(str(uuid.UUID(body["request_id"])), body["request_id"])
        return body

    def test_replacement_sends_the_example_body_and_shows_the_recorded_rule(self):
        result = self.invoke(REPLACE, RECEIPT)
        body = self.sent()
        self.assertEqual(uuid.UUID(body["request_id"]).version, 4)
        self.assertEqual(dict(body, request_id=REQUEST["request_id"]), REQUEST)
        # Every value is a string, as the server's form fields expect.
        self.assertTrue(all(isinstance(value, str) for value in body.values()))
        notice = result.stderr.splitlines()
        self.assertEqual(
            notice,
            [
                "Replace the required Actions jobs for branch main in repository 7 with 2 jobs,"
                " queue checks off. Expected rule version 2.",
                "Request ID: " + body["request_id"],
            ],
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "Replaced the required Actions jobs for branch main; rule version 3.",
                "Recorded 2 required jobs, no queue checks.",
                f"  {CI}  lint",
                f"  {CI}  test",
                "This receipt records the rule when the request was applied; a replay can"
                " describe an older rule. Current rule: gp actions workflow requirements 7"
                " --branch=main",
            ],
        )
        machine = self.invoke(
            [*REPLACE, "--request-id", REQUEST["request_id"]], RECEIPT, machine=True
        )
        self.assertEqual(json.loads(machine.stdout), RECEIPT)
        notice = json.loads(machine.stderr)
        self.assertEqual(notice.keys(), {"request_id", "warning"})
        self.assertEqual(notice["request_id"], REQUEST["request_id"])
        self.assertEqual(self.sent(), REQUEST)

    def test_queue_checks_and_nested_jobs_are_sorted_by_path_then_job(self):
        result = self.invoke(QUEUE, QUEUE_RECEIPT)
        body = self.sent()
        self.assertEqual(dict(body, request_id=QUEUE_REQUEST["request_id"]), QUEUE_REQUEST)
        lines = body["jobs"].split("\n")
        # Negative control: sorting the joined lines would put ci.yml.yml first.
        self.assertNotEqual(lines, sorted(lines))
        self.assertEqual(lines[0], f"{CI}:call/build")
        self.assertIn("with 3 jobs, queue checks on. Expected rule version 3.", result.stderr)
        self.assertIn("Recorded 3 required jobs, queue checks required.", result.stdout)
        self.assertIn(f"  {CI}  call/build", result.stdout)
        # Turning queue checks off keeps the list but must be stated explicitly.
        off = dict(QUEUE_RECEIPT, version=5, queue=False)
        args = [*QUEUE[:-1], "false"]
        args[args.index("3")] = "4"
        result = self.invoke(args, off)
        self.assertEqual(self.sent()["queue"], "false")
        self.assertIn("queue checks off", result.stderr)
        self.assertIn("no queue checks", result.stdout)

    def test_an_identical_replacement_keeps_the_version(self):
        same = dict(RECEIPT, version=2)
        result = self.invoke(REPLACE, same)
        self.assertIn(
            "No change: branch main already had this selection at rule version 2.", result.stdout
        )
        self.assertNotIn("Replaced", result.stdout)
        cleared = dict(CLEARED, version=4)
        result = self.invoke(CLEAR, cleared)
        self.assertIn("No change", result.stdout)
        self.assertIn("Recorded no required jobs, no queue checks.", result.stdout)

    def test_clear_sends_an_empty_list_and_disables_queue_checks(self):
        result = self.invoke(CLEAR, CLEARED)
        body = self.sent()
        self.assertEqual(dict(body, request_id=CLEAR_REQUEST["request_id"]), CLEAR_REQUEST)
        self.assertIn(
            "Clear every required Actions job and queue checks for branch main in repository 7."
            " Expected rule version 4.",
            result.stderr,
        )
        self.assertIn(
            "Cleared the required Actions jobs for branch main; rule version 5.", result.stdout
        )
        self.assertIn("Recorded no required jobs, no queue checks.", result.stdout)

    def test_selection_errors_fail_before_sending(self):
        sixteen = [f"j{n}" for n in range(16)]
        for args, message in (
            (BASE + ["--version", "2"], "Select the complete new list with --job"),
            ([*CLEAR, "--job", f"{CI}:test"], "--clear replaces every --job and --queue"),
            ([*CLEAR, "--queue", "false"], "--clear replaces every --job and --queue"),
            ([*BASE, "--version", "2", "--queue", "true"], "Select the complete new list"),
            ([*BASE, "--version", "2", *jobs("test")], "needs an explicit --queue true or"),
            (
                [*BASE, "--version", "2", *jobs("test", "lint", "test"), "--queue", "false"],
                "distinct workflow path and job",
            ),
            (
                [*BASE, "--version", "2", *jobs(*sixteen, "j16"), "--queue", "false"],
                "List at most 16 required jobs.",
            ),
        ):
            with self.subTest(args=args[6:]):
                result = self.invoke(args, exit_code=2)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Request ID", result.stderr)
        for entry in (
            "",
            ":",
            "test",
            f"{CI}",
            f"{CI}:",
            ":test",
            f"{CI}:1test",
            f"{CI}:te st",
            f"{CI}:call//build",
            f"{CI}:call/",
            f"{CI}:" + "a" * 129,
            ".github/workflows/ci.json:test",
            ".github/workflows/sub/ci.yml:test",
            ".github/workflows/$x.yml:test",
            f".github/workflows/{'a' * 250}.yml:test",
            f"{CI}:test\n{CI}:lint",
            f"{CI}:test\r",
            ".github/workflows/a\nb.yml:test",
            ".github/workflows/a\rb.yml:test",
        ):
            with self.subTest(entry=entry):
                args = [*BASE, "--version", "2", "--job", entry, "--queue", "false"]
                result = self.invoke(args, exit_code=2)
                self.assertTrue(
                    "Invalid --job" in result.stderr or "without CR or LF" in result.stderr,
                    result.stderr,
                )
                self.assertNotIn("\r", result.stderr)
                self.assertEqual(result.stderr.count("\n"), 1)
        for args in (
            [*BASE, "--version", "02", *jobs("test"), "--queue", "false"],
            [*BASE, "--version", "-1", *jobs("test"), "--queue", "false"],
            [*BASE, "--version", "2", *jobs("test"), "--queue", "True"],
            [*BASE, "--version", "2", *jobs("test"), "--queue", "1"],
            [*BASE, "--version", "2", *jobs("test"), "--queue", "false", "--queue", "false"],
            [*CLEAR, "--clear"],
            ["actions", "workflow", "require", "7", "--version", "2", "--clear"],
            ["actions", "workflow", "require", "7", "--branch", "main", "--clear"],
            [
                "actions",
                "workflow",
                "require",
                "0",
                "--branch",
                "main",
                "--version",
                "1",
                "--clear",
            ],
            [*BASE[:4], "--branch", "a..b", "--version", "1", "--clear"],
            [*BASE[:4], "--branch", "main\nx", "--version", "1", "--clear"],
            [*CLEAR, "--request-id", REQUEST["request_id"].upper()],
            [*CLEAR, "--jobs", f"{CI}:test"],
        ):
            with self.subTest(args=args[3:]):
                self.invoke(args, exit_code=2)
        # Positive control: exactly 16 distinct jobs, including nested keys, are accepted.
        reply = dict(
            RECEIPT,
            jobs=sorted(
                [{"path": CI, "job": name} for name in [*sixteen[:15], "call/j15"]],
                key=lambda row: row["job"],
            ),
        )
        args = [*BASE, "--version", "2", *jobs(*sixteen[:15], "call/j15"), "--queue", "false"]
        self.invoke(args, reply)
        self.assertEqual(len(self.sent()["jobs"].split("\n")), 16)

    def test_malformed_or_mismatched_receipts_are_uncertain(self):
        def changed(**fields):
            return dict(copy.deepcopy(RECEIPT), **fields)

        lint, test = RECEIPT["jobs"]
        for reply in (
            changed(version=4),
            changed(version=1),
            changed(version=0),
            changed(version="3"),
            changed(version=3.0),
            changed(version=True),
            changed(queue=True),
            changed(queue="false"),
            changed(branch="develop"),
            changed(jobs=[test, lint]),
            changed(jobs=[lint]),
            changed(jobs=[lint, test, {"path": CI, "job": "build"}]),
            changed(jobs=[lint, dict(test, job="call/test")]),
            changed(jobs=[lint, dict(test, extra=1)]),
            changed(jobs=[]),
            changed(ok=True),
            {key: value for key, value in RECEIPT.items() if key != "queue"},
            [RECEIPT],
            {"ok": True},
        ):
            with self.subTest(reply=reply):
                result = self.invoke(REPLACE, reply, exit_code=3, machine=True)
                notice, error = map(json.loads, result.stderr.splitlines())
                self.assertEqual(error["code"], "invalid_response")
                self.assertIn(f"--request-id {notice['request_id']}", error["detail"])
                self.assertIn(
                    "Keep the same branch, version, jobs and queue choice.", error["detail"]
                )
        self.invoke(REPLACE, b"not json", exit_code=3)
        # A clear must not be acknowledged by a receipt that kept jobs or queue checks.
        for reply in (RECEIPT, dict(CLEARED, queue=True), dict(QUEUE_RECEIPT, version=5)):
            with self.subTest(clear=reply):
                self.invoke(CLEAR, reply, exit_code=3)
        # Positive control for the same check: the cleared receipt itself is accepted.
        self.invoke(CLEAR, CLEARED)

    def test_refusals_add_guidance_without_retrying(self):
        branch = "release/$x"
        args = [*BASE[:4], "--branch", branch, *REPLACE[6:]]
        show = "gp actions workflow requirements 7 --branch='release/$x'"
        for key, status, part in (
            ("rule_changed", 409, f"Review the current rule with {show}"),
            ("request_id_conflict", 409, "different branch, version, job list or queue choice"),
            ("forbidden", 403, "needs repository administration"),
            ("not_found", 404, "An older server may not support changing required Actions jobs"),
            ("required_unprotected", 400, "Required jobs need a protected branch"),
        ):
            with self.subTest(key=key):
                reply = EXAMPLES[key]
                result = self.invoke(args, reply, status=status, exit_code=1)
                self.assertIn(part, result.stderr)
                self.assertIn(reply["detail"], result.stderr)
                self.assertNotIn("Outcome unknown", result.stderr)
                machine = self.invoke(args, reply, status=status, machine=True, exit_code=1)
                error = json.loads(machine.stderr.splitlines()[-1])
                self.assertEqual(
                    (error["code"], error["detail"], error["status"]),
                    (reply["code"], reply["detail"], status),
                )
        self.assertIn(
            "gp repo show 7",
            self.invoke(REPLACE, EXAMPLES["not_found"], status=404, exit_code=1).stderr,
        )
        for status, reply in (
            (500, b"<html>"),
            (503, dict(code="service_unavailable", detail="Busy.")),
            (404, b""),
        ):
            with self.subTest(status=status):
                result = self.invoke(REPLACE, reply, status=status, exit_code=1)
                self.assertIn("Outcome unknown", result.stderr)
        self.assertIn("redirect", self.invoke(REPLACE, {}, status=302, exit_code=1).stderr)

    def test_lost_response_is_retried_explicitly_and_a_replay_describes_the_recorded_rule(self):
        lost = self.invoke(REPLACE, status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, lost.stderr.splitlines())
        request_id = notice["request_id"]
        self.assertIn(
            f"Outcome unknown. Retry the identical command with --request-id {request_id}.",
            error["detail"],
        )
        self.assertIn("a new request with this version is refused as stale", error["detail"])
        self.assertEqual(error["request_id"], request_id)
        first = self.server.calls[0][-1]
        # The server replays the stored receipt even after a later change advanced the rule.
        replay = self.invoke([*REPLACE, "--request-id", request_id], RECEIPT)
        self.assertEqual(self.server.calls[0][-1], first)
        self.assertEqual(len(self.server.calls), 1)
        self.assertIn("rule version 3", replay.stdout)
        self.assertIn("a replay can describe an older rule", replay.stdout)
        self.assertNotIn("current rule is", replay.stdout.lower())
        human = self.invoke(REPLACE, status=None, exit_code=3)
        self.assertIn(
            "Outcome unknown. Retry the identical command with --request-id", human.stderr
        )

    def test_named_account_is_kept_in_suggestions(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        account = ["--account", "WORK"]
        result = self.invoke(
            [*account, *REPLACE], IDENTITY, followups=[(200, RECEIPT)], calls=2, **env
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertEqual(self.server.calls[1][1], ROUTE)
        self.assertIn(
            "gp --account WORK actions workflow requirements 7 --branch=main", result.stdout
        )
        stale = self.invoke(
            [*account, *REPLACE],
            IDENTITY,
            followups=[(409, EXAMPLES["rule_changed"])],
            calls=2,
            exit_code=1,
            **env,
        )
        self.assertIn(
            "gp --account WORK actions workflow requirements 7 --branch=main", stale.stderr
        )
        self.assertIn("Keep --account WORK and GIT_PLATFORM_TOKEN_WORK.", stale.stderr)
        lost = self.invoke(
            [*account, *REPLACE], IDENTITY, followups=[(None, {})], calls=2, exit_code=3, **env
        )
        self.assertIn("Keep --account WORK", lost.stderr)
        self.assertIn("Retry the identical command with --request-id", lost.stderr)

    def test_wrong_credentials_are_refused_locally_or_reported(self):
        self.assertIn(
            "--anonymous is only available for public reads",
            self.invoke(["--anonymous", *REPLACE], exit_code=2).stderr,
        )
        for token, message in (
            ("run_" + "a" * 43, "dispatch token can only be used with workflow dispatch"),
            ("pkg_" + "a" * 43, "package token can only be used with package commands"),
        ):
            with self.subTest(token=token[:4]):
                result = self.invoke(REPLACE, exit_code=2, GIT_PLATFORM_TOKEN=token)
                self.assertIn(message, result.stderr)
                self.assertNotIn(token, result.stderr)
        rejected = self.invoke(
            REPLACE,
            dict(code="unauthorized", detail="Authentication required."),
            status=401,
            exit_code=1,
        )
        self.assertIn("HTTP 401", rejected.stderr)
        self.assertNotIn("Outcome unknown", rejected.stderr)

    def test_native_workflow_require_keeps_its_own_route(self):
        native = [
            "workflow",
            "require",
            "7",
            "--branch",
            "main",
            "--version",
            "2",
            "--workflows",
            "",
        ]
        self.invoke(native, RECEIPT, exit_code=3)
        self.assertEqual(self.server.calls[0][1], REPOS + "/7/automation/requirements")
        self.assertNotIn("jobs", self.server.calls[0][-1])
        self.invoke(REPLACE, {"ok": True}, exit_code=3)
        self.assertEqual(self.server.calls[0][1], ROUTE)
