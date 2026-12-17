import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
PENDING = EXAMPLES["review_cli_pending"]
REJECTED = EXAMPLES["review_cli_rejected"]
REQUEST = EXAMPLES["review_cli_reject_request"]
PATH = REPOS + "/7/actions/runs/42/pending_deployments"
ROOT = ["actions", "deployment"]
LIST = [*ROOT, "pending", "7", "42"]
APPROVE = [*ROOT, "approve", "7", "42"]
SELECT = ["--environment", "Production", "--gate", "82", "--gate", "81", "--confirm"]
REJECT = [*ROOT, "reject", "7", "42", *SELECT, "--comment", REQUEST["comment"]]


class ActionsReviews(LoopbackCase):
    def test_pending_is_one_member_read_with_safe_job_and_matrix_text(self):
        row = dict(PENDING["items"][0], job_name="build\n\x1b[31m", matrix_key="0:\u202e")
        reply = dict(
            PENDING, items=[row, dict(PENDING["items"][1], current_user_can_approve=False)]
        )
        self.assertEqual(json.loads(self.invoke(LIST, reply, machine=True).stdout), reply)
        method, path, query, headers, body = self.server.calls[0]
        self.assertEqual((method, path, query, body), ("GET", PATH, {}, None))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        text = self.invoke(LIST, reply).stdout
        for part in (
            "run 42",
            "attempt 2",
            "Gate 81",
            "production",
            "job key deploy",
            "matrix",
            r"build\n\u001b",
            r"\u202e",
            row["wait_timer_ends_at"],
            row["expires_at"],
            "eligible to review: yes",
            "eligible to review: no",
        ):
            self.assertIn(part, text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertIn("No gates", self.invoke(LIST, dict(PENDING, items=[])).stdout)

    def test_reject_reports_the_actual_outcome_of_each_cell(self):
        args = [*REJECT, "--request-id", REQUEST["request_id"]]
        text = self.invoke(args, REJECTED).stdout
        method, path, query, headers, body = self.server.calls[0]
        self.assertEqual((method, path, query, body), ("POST", PATH, {}, REQUEST))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertRegex(text, "Gate 81.*one.*rejected")
        self.assertRegex(text, "Gate 82.*two.*cancelled")
        self.assertIn("earlier attempt", text)
        self.assertEqual(json.loads(self.invoke(args, REJECTED, machine=True).stdout), REJECTED)

    def test_lost_approval_preserves_order_case_and_comment_without_echo(self):
        comment = " private\n" + "é" * 991
        args = [*APPROVE, "--environment", "StAGE", *SELECT, "--comment", comment]
        result = self.invoke(args, status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, result.stderr.splitlines())
        key = notice["request_id"]
        self.assertEqual(uuid.UUID(key).version, 4)
        self.assertNotIn("private", result.stderr)
        for part in ("--request-id " + key, "order", "comment", "gate"):
            self.assertIn(part, error["detail"])
        sent = self.server.calls[0][-1]
        self.assertEqual(
            sent,
            dict(
                request_id=key,
                state="approved",
                gates="82,81",
                environments="StAGE,Production",
                comment=comment,
            ),
        )
        a, b = REJECTED["items"]
        reply = dict(
            REJECTED,
            items=[dict(a, status="expired"), dict(b, environment="stage", status="approved")],
        )
        retry = [*args, "--request-id", key]
        result = self.invoke(retry, reply)
        self.assertEqual(self.server.calls[0][-1], sent)
        self.assertRegex(result.stdout, "Gate 81.*expired")
        self.assertRegex(result.stdout, "Gate 82.*approved")
        self.assertIn("timer", result.stdout)
        self.assertNotIn("private", result.stderr)
        reply["items"][1]["status"] = "invalidated"
        self.assertIn("invalidated", self.invoke(args, reply).stdout)

    def test_local_refusals_make_no_request(self):
        args = [*APPROVE, *SELECT]
        for invalid in (
            ["--anonymous", *LIST],
            [*LIST, "--comment=private"],
            [*ROOT, "reject", "7", "42", *SELECT[:-1]],
            args[:-1],
            [*APPROVE, *SELECT[2:]],
            [*APPROVE, *SELECT[:2], "--confirm"],
            [*args, "--confirm"],
            [*args, "--environment", "PRODUCTION"],
            [*args, "--environment", ".."],
            [*args, "--environment", "a,b"],
            [*args, "--environment", "x" * 256],
            [*args, "--gate", "81"],
            [*args, "--request-id", "bad"],
            [*args, "--comment", "x" * 1001],
            [*args, "--comment", "private", "private"],
            [*args, "--comment", "private", "--comment", "private"],
            *([*args, "--gate", v] for v in ("", "0", "-1", "01", "+1", "１", "1,2", str(2**63))),
        ):
            with self.subTest(invalid=invalid):
                self.assertNotIn("private", self.invoke(invalid, exit_code=2).stderr)

    def test_unknown_global_option_does_not_echo_a_review_comment(self):
        marker = "PRIVATE_REVIEW"
        for verb in ("approve", "reject"):
            for comment in (["--comment", marker], [f"--comment={marker}"]):
                with self.subTest(verb=verb, joined=len(comment) == 1):
                    result = self.invoke(
                        ["--jsno", *ROOT, verb, "7", "42", *SELECT, *comment],
                        exit_code=2,
                        calls=0,
                    )
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn(marker, result.stderr)
                    self.assertIn("--comment", result.stderr)

    def test_invalid_documents_never_print_partial_results(self):
        a, b = PENDING["items"]
        for reply in (
            dict(PENDING, run_id=41),
            dict(PENDING, attempt=True),
            dict(PENDING, items={}),
            dict(PENDING, extra=True),
            dict(PENDING, items=[a, a]),
            dict(PENDING, items=[a, dict(a, id=82)]),
            *(
                dict(PENDING, items=[a, dict(b, **change)])
                for change in (
                    dict(id=True),
                    dict(job_id=7),
                    dict(job_id="bad key"),
                    dict(job_name=""),
                    dict(matrix_key=None),
                    dict(environment=".."),
                    dict(current_user_can_approve=1),
                    dict(expires_at="bad"),
                    dict(wait_timer_ends_at="2028-01-01T00:00:00Z"),
                )
            ),
        ):
            self.invoke(LIST, reply, machine=True, exit_code=3)
        a, b = REJECTED["items"]
        for reply in (
            dict(REJECTED, run_id=41),
            dict(REJECTED, items=[a]),
            dict(REJECTED, items=[a, a]),
            *(
                dict(REJECTED, items=[a, dict(b, **change)])
                for change in (
                    dict(id=83),
                    dict(status="approved"),
                    dict(status="waiting"),
                    dict(environment="qa"),
                    dict(comment=REQUEST["comment"]),
                )
            ),
        ):
            result = self.invoke(REJECT, reply, machine=True, exit_code=3)
            self.assertIn("--request-id", result.stderr)
            self.assertNotIn(REQUEST["comment"], result.stderr)

    def test_account_changed_before_replay(self):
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
        result = self.invoke(
            ["--account", "WORK", *REJECT, "--request-id", REQUEST["request_id"]],
            dict(identity, user="other"),
            exit_code=2,
            calls=1,
            **env,
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertIn("--request-id " + REQUEST["request_id"], result.stderr)
        self.assertNotIn(REQUEST["comment"], result.stderr)

    def test_refused_replay_retains_retry_guidance_and_discards_server_text(self):
        for code in ("forbidden", "unknown_code", "request_id_conflict"):
            result = self.invoke(
                [*REJECT, "--request-id", REQUEST["request_id"]],
                dict(code=code, detail=REQUEST["comment"]),
                status=403,
                exit_code=1,
            )
            self.assertIn("--request-id " + REQUEST["request_id"], result.stderr)
            self.assertNotIn(REQUEST["comment"], result.stderr)
