import json
import uuid

from test_gp import BASE, CREATE, EXAMPLE, FIXTURES, HEAD, PR, REPOS, TIPS, TOKEN, LoopbackCase

LANDING = json.loads((FIXTURES / "landing.json").read_text())
REPO = REPOS + "/7"
POLICY = REPO + "/merge-policy"
MERGES = REPO + "/merges"
PROJECT = ["project", "show", "7", "15"]
REVIEW = ["pr", "review", "7", "42"]
PIN = ["--generation", "2", *TIPS]
PINS = dict(generation="2", base_oid=BASE, head_oid=HEAD)
DECIDE = ["pr", "decide", "7", "42"]
CHECK = ["pr", "check", "7", "42", "tests"]
MERGE = ["pr", "merge", "7", "42", *PIN, "--method", "merge"]
CANCEL = ["merge", "cancel", "7", "23"]
SHOW = ["merge", "show", "7", "23"]
BRANCH = ["--branch", "main"]
RULE = ["policy", "show", "7", *BRANCH]
SET = ["policy", "set", "7", *BRANCH, "--version", "0", "--approvals", "1"]
REMOVE = ["policy", "remove", "7", "--branch", "retired", "--version", "1"]
INVALID = dict(code="invalid_input", detail="Unexpected field.")


class LifecycleTests(LoopbackCase):
    def test_recorded_state_and_legacy_pull_without_inventing_json(self):
        for state in ("open", "closed", "merged", None):
            row = LANDING["legacy_pull"]
            if state:
                row = dict(row, state=state)
            for args, reply in (
                (["pr", "list", "7"], dict(items=[row])),
                (["pr", "show", "7", "42"], dict(row, comments=[])),
            ):
                with self.subTest(state=state, args=args):
                    self.assertIn(state or "unknown", self.invoke(args, reply).stdout)
                    self.assertEqual(
                        json.loads(self.invoke(args, reply, machine=True).stdout), reply
                    )
        self.invoke(CREATE, LANDING["legacy_pull"])
        self.assertIn("creation", self.invoke(CREATE, LANDING["pull"]).stdout)
        self.invoke(CREATE, dict(LANDING["pull"], state="closed"), exit_code=3)
        self.invoke(["pr", "show", "7", "42"], dict(EXAMPLE["detail"], state=None), exit_code=3)

    def test_project_reads_actual_states_then_falls_back_once_for_legacy_input(self):
        board = LANDING["project_lifecycle"]
        output = self.invoke(PROJECT, board).stdout
        self.assertIn("PR #41  closed", output)
        self.assertIn("PR #42  merged", output)
        self.assertIn("Issue #1  open", output)
        self.assertEqual(self.server.calls[0][2], {"lifecycle": ["1"]})
        legacy = dict(board, items=[dict(row, state="open") for row in board["items"]])
        for machine in (False, True):
            result = self.invoke(
                ["--anonymous", *PROJECT],
                INVALID,
                status=400,
                calls=2,
                followups=[(200, legacy)],
                machine=machine,
            )
            if machine:
                self.assertEqual(json.loads(result.stdout), legacy)
            else:
                self.assertIn("PR #42  unknown", result.stdout)
                self.assertIn("Issue #1  open", result.stdout)
            self.assertEqual(result.stderr, "")
            self.assertEqual([call[2] for call in self.server.calls], [{"lifecycle": ["1"]}, {}])
            for method, path, _, headers, body in self.server.calls:
                self.assertEqual((method, path, body), ("GET", REPO + "/projects/15", None))
                self.assertNotIn("Authorization", headers)

    def test_project_fallback_never_hides_errors(self):
        for status, error in (
            (403, INVALID),
            (400, dict(INVALID, code="other")),
            (400, dict(code="invalid_input")),
            (503, INVALID),
            (404, dict(code="repository_not_found", detail="Gone.")),
        ):
            self.invoke(PROJECT, error, status=status, exit_code=1)
        denied = dict(code="forbidden", detail="Access changed.")
        for status, error in ((400, INVALID), (403, denied)):
            result = self.invoke(
                PROJECT,
                INVALID,
                status=400,
                calls=2,
                followups=[(status, error)],
                exit_code=1,
                machine=True,
            )
            self.assertEqual(json.loads(result.stderr), dict(error, status=status))


class LandingTests(LoopbackCase):
    def test_recovery_refusal_is_definite_only_for_structured_503(self):
        for args in (CANCEL, MERGE, SET, [*DECIDE, "approve", *PIN]):
            response = self.invoke(args, LANDING["recovery_required"], status=503, exit_code=1)
            self.assertIn("operator", response.stderr)
            self.assertNotIn("--request-id", response.stderr)
            self.assertNotIn("Outcome unknown", response.stderr)
            if args == CANCEL:
                self.assertIn("23", response.stderr)
        result = self.invoke(
            CANCEL, LANDING["recovery_required"], status=503, exit_code=1, machine=True
        )
        notice, error = map(json.loads, result.stderr.splitlines())
        self.assertEqual(error["request_id"], notice["request_id"])
        self.assertEqual(error["code"], "recovery_required")
        self.assertIn("operator", error["detail"])
        self.assertIn("23", error["detail"])
        self.assertNotIn("--request-id", error["detail"])
        for status, error in (
            (503, dict(code="recovery_required", detail=None)),
            (503, dict(code="recovery_required", detail="")),
            (503, dict(LANDING["recovery_required"], extra=True)),
            (503, dict(code="service_unavailable", detail="Busy.")),
            (500, LANDING["recovery_required"]),
            (409, LANDING["recovery_required"]),
            (400, b"bad"),
            (503, b"bad"),
        ):
            result = self.invoke(MERGE, error, status=status, exit_code=1, machine=True)
            notice, failure = map(json.loads, result.stderr.splitlines())
            self.assertIn("Outcome unknown", failure["detail"])
            self.assertIn("--request-id " + notice["request_id"], failure["detail"])

    def test_read_paths_anonymous_pagination_and_json(self):
        for args, path, example, query in (
            (REVIEW, PR + "/review", "missing_source", {}),
            (
                ["pr", "reviews", "7", "42", "--before", "11"],
                PR + "/reviews",
                "withdrawal",
                {"before": ["11"]},
            ),
            (
                ["pr", "checks", "7", "42", "--before", "12"],
                PR + "/checks",
                "checks",
                {"before": ["12"]},
            ),
            (["merge", "list", "7", "--before", "24"], MERGES, "attempts", {"before": ["24"]}),
            (SHOW, MERGES + "/23", "waiting", {}),
        ):
            for anonymous in (True, False):
                with self.subTest(args=args, anonymous=anonymous):
                    argv = ["--anonymous", *args] if anonymous else args
                    result = self.invoke(argv, LANDING[example], machine=True)
                    self.assertEqual(json.loads(result.stdout), LANDING[example])
                    method, target, params, headers, body = self.server.calls[0]
                    self.assertEqual((method, target, params, body), ("GET", path, query, None))
                    self.assertEqual(
                        headers.get("Authorization"), None if anonymous else "Bearer " + TOKEN
                    )
                    self.assertNotIn("Cookie", headers)
        waiting = self.invoke(["--anonymous", *SHOW], LANDING["waiting"]).stdout
        self.assertIn("submitter's original access", waiting)
        for cmd, example, marker in (
            ("pr reviews 7 42", "withdrawal", "withdraw"),
            ("pr checks 7 42", "checks", "manual tests"),
            ("merge list 7", "attempts", "PR #42"),
        ):
            items = LANDING[example]["items"]
            cursor = items[-1]["id"]
            result = self.invoke(["--anonymous", *cmd.split()], dict(items=items, next=cursor))
            self.assertIn(marker, result.stdout)
            self.assertIn(f"gp --anonymous {cmd} --before {cursor}", result.stdout)
            self.assertIn(BASE, result.stdout)
            self.assertIn(HEAD, result.stdout)
            self.assertNotIn("Historical merge evidence", result.stdout)
            self.invoke([*cmd.split(), "--before", str(cursor)], LANDING[example], exit_code=3)

    def test_policy_list_keeps_missing_refs_and_show_encodes_exact_branch(self):
        listing = ["policy", "list", "7"]
        output = self.invoke(listing, LANDING["policies"]).stdout
        self.assertIn("retired  version 1", output)
        self.assertIn("main  version 3", output)
        self.assertEqual(self.server.calls[0][1:3], (POLICY, {}))
        for args in (listing, RULE):
            self.invoke(["--anonymous", *args], exit_code=2)
            self.invoke(args, GIT_PLATFORM_TOKEN=None, exit_code=2)
            self.invoke(args, dict(code="forbidden", detail="Owner only."), status=403, exit_code=1)
        name = "release/α&beta+#prod"
        row = dict(LANDING["unprotected"], branch=name)
        result = self.invoke([*RULE[:-1], name], row, machine=True)
        self.assertEqual(json.loads(result.stdout), row)
        self.assertEqual(self.server.calls[0][1:3], (POLICY, {"branch": [name]}))

    def test_summary_separates_effective_permissions_missing_checks_and_history(self):
        for key, flags in (
            ("review", ("no", "yes", "yes")),
            ("reviewer", ("yes", "no", "yes")),
            ("missing_source", ("no", "no", "no")),
        ):
            output = self.invoke(REVIEW, LANDING[key]).stdout
            for name, value in zip(("can_decide", "can_report", "can_manage"), flags, strict=True):
                self.assertIn(f"{name} {value}", output)
        self.assertIn("comparison unavailable", output)
        self.assertIn("Historical merge evidence verified", output)
        self.assertIn(HEAD, output)
        self.assertIn("closed", self.invoke(REVIEW, LANDING["closed"]).stdout)
        summary = LANDING["blocked"]
        response = dict(summary, policy=dict(summary["policy"], checks=["build"]))
        output = self.invoke(REVIEW, response).stdout
        for marker in (
            "generation 2",
            "changes_requested",
            "request_changes  by alex",
            "Required  build  missing",
            "Optional  10  manual tests  failure",
            "by lab",
            BASE,
            HEAD,
            "queue_only",
        ):
            self.assertIn(marker, output)
        output = self.invoke(["pr", "reviews", "7", "42"], LANDING["reviews"]).stdout
        self.assertIn("Please cover the retry limit.", output)

    def test_writes_retry_only_explicitly_with_original_uuid_route_and_fields(self):
        policy = dict(
            branch="main",
            version="0",
            protected="true",
            approvals="1",
            checks="",
            queue_only="false",
        )
        writes = [
            (
                [*DECIDE, "approve", *PIN],
                PR + "/decisions",
                dict(**PINS, decision="approve", body=""),
            ),
            (
                [*DECIDE, "request_changes", *PIN, "--body", " two\nlines "],
                PR + "/decisions",
                dict(**PINS, decision="request_changes", body=" two\nlines "),
            ),
            (
                [*DECIDE, "withdraw", *PIN],
                PR + "/decisions",
                dict(**PINS, decision="withdraw", body=""),
            ),
            (
                ["pr", "close", "7", "42", "--generation", "2"],
                PR + "/state",
                dict(generation="2", state="closed"),
            ),
            (
                ["pr", "reopen", "7", "42", "--generation", "2"],
                PR + "/state",
                dict(generation="2", state="open"),
            ),
            (MERGE, PR + "/merge", dict(**PINS, method="merge")),
            ([*MERGE[:-1], "squash", "--queue"], PR + "/queue", dict(**PINS, method="squash")),
            (CANCEL, MERGES + "/23/cancel", {}),
            (SET, POLICY, policy),
            (
                [*SET, "--checks", "tests,build", "--queue-only"],
                POLICY,
                dict(policy, checks="tests,build", queue_only="true"),
            ),
            (
                REMOVE,
                POLICY,
                dict(policy, branch="retired", version="1", protected="false", approvals="0"),
            ),
        ]
        for status in ("pending", "success", "failure", "cancelled"):
            writes.append(
                ([*CHECK, status, *PIN], PR + "/checks", dict(**PINS, name="tests", status=status))
            )
        for args, path, fields in writes:
            with self.subTest(args=args):
                self.invoke(["--anonymous", *args], exit_code=2)
                lost = self.invoke(args, status=None, exit_code=3, machine=True)
                notice, error = map(json.loads, lost.stderr.splitlines())
                key = notice["request_id"]
                self.assertEqual(str(uuid.UUID(key)), key)
                self.assertEqual(error["request_id"], key)
                self.assertIn("--request-id " + key, error["detail"])
                method, target, params, headers, body = self.server.calls[0]
                self.assertEqual((method, target, params), ("POST", path, {}))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(body, dict(fields, request_id=key))
                receipt = LANDING["accepted" if "method" in fields else "ack"]
                retry = self.invoke([*args, "--request-id", key], receipt, machine=True)
                self.assertEqual(json.loads(retry.stderr), notice)
                self.assertEqual(json.loads(retry.stdout), receipt)
                self.assertEqual(self.server.calls[0][1], path)
                self.assertEqual(self.server.calls[0][4], body)

    def test_conflict_or_permission_loss_never_resubmits_or_uses_anonymous(self):
        for args, status, error in (
            (MERGE, 409, LANDING["merge_blocked"]),
            (MERGE, 409, EXAMPLE["error"]),
            ([*DECIDE, "approve", *PIN], 409, LANDING["state_changed"]),
            (SET, 409, LANDING["policy_changed"]),
            (CANCEL, 409, LANDING["attempt_finished"]),
            ([*CHECK, "success", *PIN], 403, dict(code="forbidden", detail="Owner only.")),
            (
                [*DECIDE, "approve", *PIN],
                403,
                dict(code="forbidden", detail="Independent writer only."),
            ),
            (REVIEW, 401, dict(code="invalid_credentials", detail="Revoked.")),
            (SHOW, 404, dict(code="repository_not_found", detail="Gone.")),
        ):
            result = self.invoke(args, error, status=status, exit_code=1)
            self.assertIn(error["code"], result.stderr)
            self.assertNotIn("Outcome unknown", result.stderr)
            self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + TOKEN)

    def test_human_receipt_and_status_are_separate_even_on_lookup_failure(self):
        queued = [*MERGE[:-1], "squash", "--queue"]
        for args, reply, marker in (
            (MERGE, dict(LANDING["stale"], method="merge", queued=False), "stale"),
            (queued, LANDING["waiting"], "waiting"),
            (queued, LANDING["recovery"], "operator"),
        ):
            result = self.invoke(args, LANDING["accepted"], followups=[(200, reply)], calls=2)
            self.assertIn("Attempt 23 accepted", result.stdout)
            self.assertIn("gp merge show 7 23", result.stdout)
            self.assertIn(marker, result.stdout)
            self.assertNotIn("merged", result.stdout)
            self.assertEqual(self.server.calls[1][:3], ("GET", MERGES + "/23", {}))
        for status, error in (
            (503, LANDING["recovery_required"]),
            (200, LANDING["merge"]),
            (200, LANDING["squash"]),
            (200, dict(LANDING["merge"], id=23, generation=1)),
        ):
            result = self.invoke(MERGE, LANDING["accepted"], followups=[(status, error)], calls=2)
            self.assertIn("Attempt 23 accepted", result.stdout)
            self.assertNotIn("merged", result.stdout)
            self.assertIn("gp merge show 7 23", result.stderr)
            self.assertNotIn("--request-id", result.stderr)
        result = self.invoke(MERGE, {"id": 24}, followups=[(200, LANDING["merge"])], calls=2)
        self.assertIn("Attempt 24 accepted", result.stdout)
        self.assertIn("Historical merge evidence verified", result.stdout)
        self.assertIn("acknowledged", self.invoke(CANCEL, LANDING["ack"]).stdout)

    def test_policy_acknowledges_original_edit_then_reads_current_rule(self):
        for args, current in (
            (SET, LANDING["policy"]),
            (REMOVE, dict(LANDING["unprotected"], branch="retired", version=2)),
        ):
            result = self.invoke(args, LANDING["policy_saved"], followups=[(200, current)], calls=2)
            self.assertIn("acknowledged", result.stdout)
            self.assertIn(f"version {current['version']}", result.stdout)
            self.assertEqual(
                self.server.calls[1][:3], ("GET", POLICY, {"branch": [current["branch"]]})
            )
        result = self.invoke(SET, LANDING["ack"], followups=[(403, INVALID)], calls=2)
        self.assertIn("gp policy show 7 --branch=main", result.stderr)
        self.assertNotIn("Outcome unknown", result.stderr)

    def test_verified_history_and_current_reachability_are_independent(self):
        for key in ("merge", "squash", "unverifiable"):
            row = LANDING[key]
            args = [*SHOW[:-1], str(row["id"])]
            result = row["result"]
            output = self.invoke(args, row).stdout
            for field in ("oid", "tree"):
                self.assertIn(result[field], output)
            self.assertIn("Parents  " + " ".join(result["parents"]) + "\n", output)
            self.assertIn("head_oid  " + HEAD, output)
            if not result["verified"]:
                self.assertIn("evidence unverified", output)
                self.assertIn("current target  unknown", output)
                self.assertNotIn("evidence verified", output)
                continue
            for reachable, marker in ((False, "no"), (None, "unknown"), (True, "yes")):
                snapshot = dict(row, result=dict(result, reachable=reachable))
                output = self.invoke(args, snapshot).stdout
                self.assertIn("evidence verified", output)
                self.assertIn("current target  " + marker, output)
        for status in ("publishing", "blocked", "failed", "conflict", "cancelled"):
            self.assertIn(status, self.invoke(SHOW, dict(LANDING["waiting"], status=status)).stdout)

    def test_invalid_inputs_fail_before_sending_any_payload(self):
        for args in (
            [*DECIDE, "request_changes", *PIN, "--body", " \n"],
            [*DECIDE, "approve", *PIN, "--body", "x" * 4001],
            [*DECIDE, "approve", *TIPS],
            [*CHECK, "pending", *PIN, "--generation", "3"],
            [*CHECK[:-1], "Tests", "success", *PIN],
            [*CHECK, "passed", *PIN],
            [*MERGE, "--queue", "--queue"],
            [*MERGE, "--method", "squash"],
            [*MERGE[:4], "--generation", "2", "--method", "merge"],
            [*MERGE[:4], "--generation", "0", *TIPS, "--method", "merge"],
            [*MERGE[:4], *PIN],
            [*MERGE[:7], "A" * 40, *MERGE[8:]],
            [*MERGE[:7], "a" * 64, *MERGE[8:]],
            ["pr", "close", "7", "42"],
            [*REMOVE, "--queue-only"],
            [*REMOVE[:-1], "01"],
            [*SET[:-1], "11"],
            [*SET, "--checks", "tests,tests"],
            [*SET, "--checks", "a,"],
            [*SET, "--checks", "build, tests"],
            [*SET, "--checks", ",".join(map(str, range(17)))],
            [*RULE[:-1], "é" * 128],
            [*RULE[:-1], "a/../b"],
            [*RULE[:-1], "main.lock"],
            [*CANCEL, "--request-id", "bad"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)

    def test_bad_receipt_is_uncertain_and_bad_reads_expose_no_partial_results(self):
        for args, status, reply in (
            (MERGE, 200, LANDING["ack"]),
            (MERGE, 201, LANDING["accepted"]),
            (MERGE, 200, {"id": True}),
            (MERGE, 200, dict(id=23, status="merged")),
            (SET, 200, LANDING["policy"]),
            (CANCEL, 200, {"ok": 1}),
        ):
            result = self.invoke(args, reply, status=status, machine=True, exit_code=3)
            notice, error = map(json.loads, result.stderr.splitlines())
            self.assertIn("--request-id " + notice["request_id"], error["detail"])
        review = LANDING["review"]
        policy = LANDING["policy"]
        decision = review["decisions"][0]
        check = review["checks"][0]
        row = LANDING["squash"]
        proof = row["result"]
        for args, data in (
            (REVIEW, dict(review, revision=None)),
            (REVIEW, dict(review, generation=True)),
            (REVIEW, dict(review, can_manage=0)),
            (REVIEW, dict(review, decisions=[dict(decision, generation=1)])),
            (REVIEW, dict(review, decisions=[dict(decision, decision="withdraw")])),
            (REVIEW, dict(review, checks=[dict(check, base_oid=HEAD)])),
            (REVIEW, dict(review, checks=[dict(check, producer="runner")])),
            (REVIEW, dict(review, blockers=["queue_only", "changes_requested"])),
            (REVIEW, dict(review, attempt=dict(row, number=43))),
            (["--anonymous", *REVIEW], review),
            (RULE, dict(policy, checks=["tests", "tests"])),
            (RULE, dict(policy, protected=False)),
            (RULE, dict(policy, approvals=True)),
            (RULE, dict(policy, branch="other")),
            (["policy", "list", "7"], dict(items=[LANDING["unprotected"]])),
            (["merge", "list", "7"], dict(items=[row], next=None)),
            (SHOW, dict(row, result=None)),
            (SHOW, dict(row, result=dict(proof, verified=False))),
            (SHOW, dict(row, result=dict(proof, parents=[BASE, HEAD]))),
            (SHOW, dict(row, result=dict(proof, tree="A" * 40))),
            (SHOW, dict(row, method="merge", result=dict(proof, parents=[HEAD, BASE]))),
            (SHOW, dict(row, status="failed")),
            (SHOW, dict(row, token=TOKEN)),
            (SHOW, LANDING["merge"]),
            (["pr", "reviews", "7", "42"], dict(items=[decision], next=None)),
            (["pr", "checks", "7", "42"], dict(items=[check], next=12)),
        ):
            with self.subTest(args=args, data=data):
                self.invoke(args, data, machine=True, exit_code=3)

    def test_terminal_controls_escaped_and_json_faithful(self):
        unsafe = "before\x1b[2J\r\u202eafter"
        reviews = dict(items=[dict(LANDING["reviews"]["items"][0], body=unsafe)], next=None)
        for args, data in (
            (SHOW, dict(LANDING["stale"], reason=unsafe)),
            (["pr", "reviews", "7", "42"], reviews),
            (["policy", "list", "7"], dict(items=[dict(LANDING["policy"], branch="a\u202eb")])),
        ):
            output = self.invoke(args, data).stdout
            self.assertNotIn("\x1b", output)
            self.assertNotIn("\u202e", output)
            self.assertIn("\\u202e", output)
            self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
