import hashlib
import json
import tempfile
import uuid
from pathlib import Path

from test_gp import BASE, FIXTURES, HEAD, PR, REPOS, TIPS, TOKEN, LoopbackCase
from test_landing import LANDING, REVIEW, RULE

EXAMPLES = json.loads((FIXTURES / "runs.json").read_text())
AUTOMATION = REPOS + "/7/automation"
WORKFLOWS = AUTOMATION + "/workflows"
RUNS = AUTOMATION + "/runs"
REQUIREMENTS = AUTOMATION + "/requirements"
TOKENS = ["auth", "dispatch-tokens"]
TOKEN_PATH = "/api/v1/account/dispatch-tokens"
DISPATCH_TOKEN = EXAMPLES["created_dispatch_token"]["token"]
LIST = ["workflow", "list", "7"]
SHOW = ["workflow", "show", "7", "8"]
HISTORY = ["workflow", "history", "7", "8"]
DISPATCH = ["workflow", "dispatch", "7", "8", "--oid", BASE]
BRANCH = ["--branch", "main"]
REQUIRED = ["workflow", "requirements", "7", *BRANCH]
REQUIRE = ["workflow", "require", "7", *BRANCH, "--version", "4", "--workflows"]
RUN = ["run", "show", "7", "51"]
LOGS = ["run", "logs", "7", "51"]
CHECKS = ["pr", "runner-checks", "7", "42"]
PULL = ["pr", "run", "7", "42", "8", "--generation", "2", *TIPS]
LIST_RUNS = ["run", "list", "7"]


class AutomationTests(LoopbackCase):
    def test_invisible_ref_bytes_survive_shell_hints(self):
        ref = "topic/\u200bhidden'"
        quoted = "$'" + "".join(f"\\x{byte:02x}" for byte in ref.encode()) + "'"
        page = {"items": [dict(EXAMPLES["runs"]["items"][0], ref=ref)], "next": 52}
        output = self.invoke([*LIST_RUNS, "--ref", ref], page).stdout
        self.assertIn(f"gp run list 7 --ref={quoted} --before 52", output)
        require = [*REQUIRE[:4], ref, *REQUIRE[5:], ""]
        remove = ["policy", "remove", "7", "--branch", ref, "--version", "4"]
        for message in (
            self.invoke(require, EXAMPLES["ack"]).stdout,
            self.invoke(require, EXAMPLES["policy_changed"], status=409, exit_code=1).stderr,
            self.invoke(remove, EXAMPLES["requirements_present"], status=409, exit_code=1).stderr,
        ):
            self.assertNotIn("\u200b", message)
            self.assertIn(f"gp workflow requirements 7 --branch={quoted}", message)

    def test_automation_recovery_refusal_and_uncertain_responses(self):
        args = [*REQUIRE, "tests"]
        refusal = LANDING["recovery_required"]
        response = self.invoke(args, refusal, status=503, exit_code=1)
        self.assertIn("operator for repository 7", response.stderr)
        self.assertNotIn("Outcome unknown", response.stderr)
        for reply in (dict(refusal, detail=None), dict(refusal, code="service_unavailable")):
            response = self.invoke(args, reply, status=503, exit_code=1)
            self.assertIn("Outcome unknown", response.stderr)
            self.assertIn("--request-id", response.stderr)

    def test_member_reads_match_shared_examples(self):
        for args, path, query, key, label in (
            (LIST, WORKFLOWS, {}, "workflows", "tests"),
            (SHOW, WORKFLOWS + "/8", {}, "workflow", "/usr/bin/python3"),
            (
                HISTORY,
                WORKFLOWS + "/8/history",
                {},
                "history",
                "gp workflow history 7 8 --before 8",
            ),
            (REQUIRED, REQUIREMENTS, {"branch": ["main"]}, "requirements", "tests"),
            (LIST_RUNS, RUNS, {}, "runs", "waiting"),
            (RUN, RUNS + "/51", {}, "run", "2600 ms"),
            (LOGS, RUNS + "/51/log", {}, "log", "Ran 4 tests"),
            (CHECKS, PR + "/runner-checks", {}, "runner_checks", "gp run show 7 52"),
            (TOKENS, TOKEN_PATH, {}, "dispatch_tokens", "repo 7  workflow 8"),
        ):
            with self.subTest(args=args):
                reply = EXAMPLES[key]
                result = self.invoke(args, reply)
                self.assertIn(label, result.stdout)
                self.assertEqual(result.stderr, "")
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("GET", path, query, None))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)
                self.invoke(["--anonymous", *args], exit_code=2)

    def test_workflow_artifact_audiences(self):
        for scope in ({}, {"restricted": True}, {"space": "f" * 32, "version": 2}):
            reply = dict(EXAMPLES["workflow"])
            declaration = {"filename": "report.zip", **scope}
            steps = [dict(reply["expanded"][0], artifact=declaration)]
            reply.update(expanded=steps, definition=dict(reply["definition"], steps=steps))
            self.assertEqual(json.loads(self.invoke(SHOW, reply, machine=True).stdout), reply)
        declaration["version"] = False
        self.invoke(SHOW, reply, machine=True, exit_code=3)

    def test_pagination_exact_filters_and_unicode_refs(self):
        ref = "topic/é&x+y#one"
        row = dict(EXAMPLES["runs"]["items"][0], ref=ref)
        args = [
            *LIST_RUNS,
            "--name",
            "tests",
            "--trigger",
            "pull",
            "--status",
            "waiting",
            "--ref",
            ref,
        ]
        page = dict(items=[row], next=52)
        out = self.invoke([*args, "--before", "53"], page).stdout
        params = dict(
            name=["tests"], trigger=["pull"], status=["waiting"], ref=[ref], before=["53"]
        )
        self.assertEqual(self.server.calls[0][2], params)
        for part in (
            "--name=tests",
            "--status=waiting",
            "--trigger=pull",
            ref,
            "--before 52",
            "Rerun of 51",
            BASE,
            HEAD,
        ):
            self.assertIn(part, out)
        self.invoke(args, EXAMPLES["runs"], exit_code=3)
        for cmd, key, cursor in (
            (TOKENS, "dispatch_tokens", 3),
            (HISTORY, "history", 8),
            (LIST_RUNS, "runs", 51),
        ):
            with self.subTest(command=cmd):
                reply = dict(EXAMPLES[key], next=cursor)
                out = self.invoke([*cmd, "--before", "100"], reply).stdout
                self.assertEqual(self.server.calls[0][2]["before"], ["100"])
                self.assertIn(f"--before {cursor}", out)
                self.invoke([*cmd, "--before", str(cursor)], reply, exit_code=3)
                self.invoke(cmd, dict(reply, next=cursor + 1), exit_code=3)

    def test_every_mutation_sends_pinned_strings_and_retries_explicitly(self):
        for args, path, fields, response, label in (
            (
                ["workflow", "disable", "7", "8"],
                WORKFLOWS + "/8/disable",
                {},
                "published",
                "revision ID",
            ),
            (DISPATCH, WORKFLOWS + "/8/dispatch", dict(oid=BASE), "accepted", "Run ID"),
            (
                PULL,
                PR + "/runs",
                dict(workflow_id="8", generation="2", base_oid=BASE, head_oid=HEAD),
                "accepted",
                "Run ID",
            ),
            (["run", "rerun", "7", "51"], RUNS + "/51/rerun", {}, "accepted", "Run ID"),
            (["run", "cancel", "7", "52"], RUNS + "/52/cancel", {}, "ack", "gp run show 7 52"),
            (
                [*REQUIRE, "tests,build"],
                REQUIREMENTS,
                dict(branch="main", version="4", workflows="tests,build"),
                "ack",
                "gp workflow requirements",
            ),
            (
                [*REQUIRE, ""],
                REQUIREMENTS,
                dict(branch="main", version="4", workflows=""),
                "ack",
                "gp workflow requirements",
            ),
        ):
            with self.subTest(args=args):
                reply = EXAMPLES[response]
                lost = self.invoke(args, status=None, exit_code=3, machine=True)
                notice, error = map(json.loads, lost.stderr.splitlines())
                request_id = notice["request_id"]
                self.assertEqual(uuid.UUID(request_id).version, 4)
                self.assertIn("--request-id " + request_id, error["detail"])
                original = self.server.calls[0][-1]
                result = self.invoke([*args, "--request-id", request_id], reply)
                self.assertIn(request_id, result.stderr)
                self.assertIn(label, result.stdout)
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params), ("POST", path, {}))
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(body, original)
                self.assertEqual(body, dict(fields, request_id=request_id))
                machine = self.invoke(args, reply, machine=True)
                self.assertEqual(json.loads(machine.stdout), reply)
                self.invoke(["--anonymous", *args], exit_code=2)

    def test_dispatch_namespaces_original_credential_and_no_followup(self):
        fields = EXAMPLES["dispatch"]
        cmd = [*DISPATCH, "--request-id", fields["request_id"]]
        for credential, run in ((DISPATCH_TOKEN, 51), (TOKEN, 52), ("run_" + "y" * 43, 53)):
            env = {"GIT_PLATFORM_TOKEN": credential}
            lost = self.invoke(cmd, status=None, exit_code=3, **env)
            self.assertIn("original credential", lost.stderr)
            self.assertNotIn(credential, lost.stderr)
            result = self.invoke(cmd, dict(id=run), **env)
            self.assertIn(BASE, result.stderr)
            self.assertIn(str(run), result.stdout)
            self.assertNotIn("gp run show", result.stdout)
            self.assertNotIn(credential, result.stdout + result.stderr)
            method, path, _, headers, body = self.server.calls[0]
            self.assertEqual((method, path, body), ("POST", WORKFLOWS + "/8/dispatch", fields))
            self.assertEqual(headers["Authorization"], "Bearer " + credential)
        conflict = self.invoke(
            cmd,
            EXAMPLES["request_id_conflict"],
            status=409,
            exit_code=1,
            GIT_PLATFORM_TOKEN=DISPATCH_TOKEN,
        )
        self.assertIn("request_id_conflict", conflict.stderr)
        self.assertNotIn("Outcome unknown", conflict.stderr)
        stale = self.invoke(
            cmd,
            EXAMPLES["workflow_changed"],
            status=409,
            exit_code=1,
            GIT_PLATFORM_TOKEN=DISPATCH_TOKEN,
        )
        self.assertIn("issuer", stale.stderr)
        self.assertNotIn("Refresh the workflow", stale.stderr)

    def test_dispatch_token_isolation_redirect_and_advice(self):
        package = "pkg_" + "z" * 43
        for token, commands in (
            (
                DISPATCH_TOKEN,
                [
                    LIST,
                    SHOW,
                    LIST_RUNS,
                    LOGS,
                    PULL,
                    CHECKS,
                    REVIEW,
                    TOKENS,
                    ["repo", "show", "7"],
                    ["package", "list", "7"],
                    ["auth", "package-tokens"],
                ],
            ),
            (package, [DISPATCH, LIST_RUNS, TOKENS, PULL]),
        ):
            for args in commands:
                with self.subTest(args=args):
                    out = self.invoke(args, exit_code=2, GIT_PLATFORM_TOKEN=token)
                    self.assertNotIn(token, out.stderr)
                    self.assertNotIn("gp repo show", out.stderr)
        for status in (307, 401, 403, 404, 503):
            failure = dict(code="forbidden", detail="Denied " + DISPATCH_TOKEN)
            out = self.invoke(
                DISPATCH, failure, status=status, exit_code=1, GIT_PLATFORM_TOKEN=DISPATCH_TOKEN
            )
            self.assertNotIn(DISPATCH_TOKEN, out.stderr)
            self.assertNotIn("gp repo show", out.stderr)
            if status in (401, 403, 404):
                self.assertIn("dispatch token", out.stderr)
            elif status == 307:
                self.assertIn("redirect", out.stderr)
        for prefix in ("run_", "pkg_"):
            legacy = prefix + "x" * 39
            self.invoke(LIST, EXAMPLES["workflows"], GIT_PLATFORM_TOKEN=legacy)
            self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + legacy)
        self.invoke(
            ["--anonymous", *REVIEW],
            dict(LANDING["review"], can_report=False, can_manage=False),
            GIT_PLATFORM_TOKEN=DISPATCH_TOKEN,
        )
        self.assertNotIn("Authorization", self.server.calls[0][3])

    def test_prior_server_not_found_and_denials_stay_distinct(self):
        missing = dict(code="not_found", detail="No such route.")
        for args in (LIST, LIST_RUNS, REQUIRED, CHECKS, TOKENS):
            result = self.invoke(args, missing, status=404, exit_code=1)
            self.assertIn("may not support automation", result.stderr)
            result = self.invoke(args, missing, status=404, machine=True, exit_code=1)
            self.assertEqual(json.loads(result.stderr), dict(missing, status=404))
        for args, status, code in (
            (SHOW, 404, "not_found"),
            (LIST, 404, "repository_not_found"),
            (CHECKS, 403, "forbidden"),
            (LIST_RUNS, 401, "invalid_credentials"),
        ):
            denied = self.invoke(args, dict(missing, code=code), status=status, exit_code=1)
            self.assertIn(code, denied.stderr)
            self.assertNotIn("may not support", denied.stderr)
        self.invoke(RULE, LANDING["policy"])
        self.invoke(["auth", "tokens"], dict(items=[], next=None))
        self.invoke(REVIEW, LANDING["review"])

    def test_missing_pull_trigger_does_not_identify_a_fork(self):
        unavailable = dict(code="run_unavailable", detail="Refresh the run and its source.")
        result = self.invoke(PULL, unavailable, status=409, exit_code=1)
        self.assertIn("run_unavailable", result.stderr)
        self.assertNotIn("fork", result.stderr.lower())

    def test_runner_only_blocker_keeps_private_reads_separate(self):
        summary = dict(
            LANDING["review"],
            checks=[],
            policy=dict(LANDING["policy"], checks=[]),
            blockers=["checks_required"],
        )
        member = self.invoke(REVIEW, summary).stdout
        self.assertIn("Required checks have not passed", member)
        self.assertIn("gp pr runner-checks 7 42", member)
        guest = self.invoke(
            ["--anonymous", *REVIEW], dict(summary, can_report=False, can_manage=False)
        ).stdout
        self.assertIn("Required checks have not passed", guest)
        self.assertNotIn("runner", guest)
        self.assertNotIn("Authorization", self.server.calls[0][3])
        checks = EXAMPLES["runner_checks"]
        item = dict(checks["items"][0], enabled=False, run_id=None, status=None)
        out = self.invoke(CHECKS, dict(checks, revision=None, items=[item])).stdout
        self.assertIn("no applicable run", out)
        self.assertIn("disabled", out)
        self.assertIn("unavailable", out)
        remove = ["policy", "remove", "7", *BRANCH, "--version", "4"]
        out = self.invoke(remove, EXAMPLES["requirements_present"], status=409, exit_code=1)
        self.assertIn("gp workflow requirements", out.stderr)
        out = self.invoke([*REQUIRE, ""], EXAMPLES["policy_changed"], status=409, exit_code=1)
        self.assertIn("gp workflow requirements", out.stderr)

    def test_local_validation_stops_before_transport(self):
        for args in (
            [*DISPATCH[:-1], "A" * 40],
            [*DISPATCH, "--oid", BASE],
            [*PULL[:-1], "a" * 64],
            [*PULL, "--generation", "3"],
            [*PULL, "--request-id", EXAMPLES["pull_dispatch"]["request_id"].upper()],
            [*DISPATCH, "--request-id", uuid.uuid4().hex],
            [*REQUIRE, "tests,tests"],
            [*REQUIRE, "Bad"],
            [*REQUIRE, ",".join(str(n) for n in range(17))],
            REQUIRE,
            [*SHOW[:-1], "01"],
            [*RUN[:-1], "0"],
            [*LIST_RUNS, "--trigger", "all"],
            [*LIST_RUNS, "--status", "failure"],
            [*LIST_RUNS, "--ref", "../unsafe"],
            [*LIST_RUNS, "--name", "x" * 33],
            [*TOKENS, "--before", "0"],
            [*HISTORY, "--before", "-1"],
            [*LOGS, "--find", ""],
            [*LOGS, "--find", "x" * 201],
            [*LOGS, "--context", "11"],
            [*LOGS, "--context", "-1"],
            [*LOGS, "--step", "a/b"],
            [*LOGS, "--find", "a", "--find", "b"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        for flag, value in (("--step", "unit"), ("--find", "tests"), ("--context", "0")):
            self.invoke([*LOGS, flag, value], machine=True, exit_code=2)

    def test_log_search_is_literal_step_relative_and_local(self):
        log = dict(
            chunks=[
                dict(step="unit", text="outside\nleft\n\n.*\ncontext\n.*\nright\nlast\noutside\n"),
                dict(step="lint", text=".*\n"),
            ],
            truncated=True,
            expired=False,
        )
        result = self.invoke([*LOGS, "--step", "unit", "--find", ".*"], log)
        self.assertEqual(self.server.calls[0][1:3], (RUNS + "/51/log", {}))
        out = result.stdout
        self.assertNotIn("outside", out)
        self.assertNotIn("lint", out)
        self.assertIn("unit:2  left", out)
        self.assertIn("unit:3  \n", out)
        self.assertEqual(out.count("context"), 1)
        self.assertIn("unit:8  last", out)
        self.assertIn("truncated", out)
        for line in (4, 6):
            self.assertIn(f"{self.origin}/repos/7/runs/51#step-unit-L{line}  .*", out)
        out = self.invoke([*LOGS, "--find", ".*", "--context", "0"], log).stdout
        self.assertNotIn("context", out)
        self.assertIn("#step-lint-L1", out)
        self.assertEqual(out.count("#step-"), 3)
        out = self.invoke([*LOGS, "--find", "LEFT"], log).stdout
        self.assertIn("No matches", out)
        self.assertIn("truncated", out)
        out = self.invoke([*LOGS, "--find", "right\nlast", "--context", "0"], log).stdout
        self.assertIn("#step-unit-L7", out)
        self.assertIn("#step-unit-L8", out)
        self.assertNotIn("context", out)

    def test_terminal_controls_blank_lines_and_json_fidelity(self):
        raw = "\n\x1b[2J\r\t\u009b\u202e\x00\u2028⛄\n\nend\n"
        reply = dict(EXAMPLES["log"], chunks=[dict(step="unit", text=raw)])
        for flags in ([], ["--find", "\x1b", "--context", "10"]):
            out = self.invoke([*LOGS, *flags], reply).stdout
            self.assertIn(r"\x1b[2J\r\t\x9b\u202e\x00\u2028⛄", out)
            self.assertTrue(all(c.isprintable() or c == "\n" for c in out))
            self.assertEqual(len(out.splitlines()), 4)
            self.assertIn("unit:1  \n", out)
            self.assertIn("unit:3  \n", out)
            self.assertIn("unit:4  end", out)
        machine = self.invoke(LOGS, reply, machine=True)
        self.assertEqual(json.loads(machine.stdout), reply)
        for key, label in (("unpublished_log", "pending"), ("expired", "expired")):
            output = self.invoke([*LOGS, "--find", "x" * 200], EXAMPLES[key]).stdout
            self.assertIn(label, output)
            self.assertNotIn("No matches", output)
        limit = dict(EXAMPLES["log"], chunks=[dict(step="unit", text="\ufffd" * (256 * 1024))])
        self.assertEqual(json.loads(self.invoke(LOGS, limit, machine=True).stdout), limit)

    def test_malformed_nested_data_and_secrets_never_reach_stdout(self):
        workflow = EXAMPLES["workflow"]
        definition = workflow["definition"]
        step = workflow["expanded"][0]
        run = EXAMPLES["run"]
        result = run["steps"][0]
        log = EXAMPLES["log"]
        checks = EXAMPLES["runner_checks"]
        row = checks["items"][0]
        token = EXAMPLES["dispatch_tokens"]["items"][0]
        for args, reply in (
            (SHOW, dict(workflow, id=9)),
            (LIST, dict(items=[workflow, workflow])),
            (SHOW, dict(workflow, author="bad\nactor")),
            (SHOW, dict(workflow, enabled=1)),
            (SHOW, dict(workflow, created_at="2026-12-12T19:00:00+03:00")),
            (SHOW, dict(workflow, enabled=False)),
            (SHOW, dict(workflow, next_at="yesterday")),
            (SHOW, dict(workflow, definition=dict(definition, steps=[dict(uses=True)]))),
            (SHOW, dict(workflow, definition=dict(definition, triggers=["manual", "manual"]))),
            (SHOW, dict(workflow, definition=dict(definition, interval=True))),
            (SHOW, dict(workflow, expanded=[dict(step, seconds=True)])),
            (SHOW, dict(workflow, expanded=[dict(step, argv=["/usr/bin/false"])])),
            (SHOW, dict(workflow, expanded=[dict(uses=6)])),
            (HISTORY, dict(items=[workflow, EXAMPLES["reusable"]], next=None)),
            (REQUIRED, dict(EXAMPLES["requirements"], branch="other")),
            (REQUIRED, dict(EXAMPLES["requirements"], workflows=["tests", "build"])),
            (RUN, dict(run, number=None)),
            (RUN, dict(run, status="unknown")),
            (RUN, dict(run, trigger="manual")),
            (RUN, dict(run, oid="A" * 40)),
            (RUN, dict(run, finished_at=None)),
            (RUN, dict(run, reason="interrupted")),
            (RUN, dict(run, retry_of=51)),
            (RUN, dict(run, id=52)),
            (RUN, dict(run, steps=[dict(result, duration_ms=False)])),
            (RUN, dict(run, steps=[dict(result, exit_code=True)])),
            (RUN, dict(run, steps=[result, result])),
            (LIST_RUNS, dict(items=[run], next=None)),
            (LOGS, dict(log, expired=True)),
            (LOGS, dict(log, truncated=1)),
            (LOGS, dict(log, chunks=log["chunks"] * 2)),
            (LOGS, dict(log, chunks=[dict(step="unit", text="\ud800")])),
            (LOGS, dict(log, chunks=[dict(step="unit", text="x" * (256 * 1024 + 1))])),
            (LOGS, b'{"chunks":[],"expired":false,"expired":true,"truncated":false}'),
            (CHECKS, dict(checks, items=[dict(row, run_id=None)])),
            (CHECKS, dict(checks, items=[dict(row, status=None)])),
            (CHECKS, dict(checks, revision=None)),
            (CHECKS, dict(checks, revision=dict(checks["revision"], head_oid="bad"))),
            (TOKENS, dict(items=[EXAMPLES["created_dispatch_token"]], next=None)),
            (
                TOKENS,
                dict(items=[dict(token, issuance_id=token["issuance_id"].upper())], next=None),
            ),
            (TOKENS, dict(items=[dict(token, workflow_id=True)], next=None)),
        ):
            with self.subTest(args=args):
                error = self.invoke(args, reply, machine=True, exit_code=3)
                self.assertEqual(json.loads(error.stderr)["code"], "invalid_response")
                self.assertNotIn(DISPATCH_TOKEN, error.stderr)

    def test_reusable_definitions_and_branch_states(self):
        for key, label in (
            ("caller", "uses 6"),
            ("blocked_caller", "disabled or blocked"),
            ("reusable", "reusable only"),
        ):
            row = EXAMPLES[key]
            result = self.invoke([*SHOW[:-1], str(row["id"])], row)
            self.assertIn(label, result.stdout)
            self.assertIn("/usr/bin/python3", result.stdout)
        branch = dict(
            EXAMPLES["run"],
            number=None,
            generation=None,
            base_oid=None,
            trigger="branch",
            ref="main",
        )
        for status, reason in (
            ("success", None),
            ("blocked", "workflow_changed"),
            ("stale", "source_changed"),
            ("failed", "output_limit"),
            ("cancelled", "cancelled"),
            ("recovery_required", "recovery_required"),
            ("cancelling", None),
        ):
            row = dict(branch, status=status, reason=reason)
            if status in ("recovery_required", "cancelling"):
                row["finished_at"] = None
            result = self.invoke(RUN, row)
            self.assertIn(status, result.stdout)
            if reason:
                self.assertIn(reason, result.stdout)
            self.assertNotIn("PR #", result.stdout)
            if status == "recovery_required":
                self.assertIn("operator", result.stdout)


class WorkflowFiles(LoopbackCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "definition.json"
        self.raw = EXAMPLES["publish"]["definition"].encode()
        self.path.write_bytes(self.raw)
        options = ["7", "tests", "--version", "1", "--file", str(self.path)]
        self.publish = ["workflow", "publish", *options]
        self.validate = ["workflow", "validate", *options]

    def test_validation_is_a_read_and_previews_exact_steps(self):
        validate = dict(EXAMPLES["publish"])
        del validate["request_id"]
        result = self.invoke(self.validate, EXAMPLES["validated"])
        for part in (
            "main",
            "manual",
            "external",
            "pull",
            "60 minutes UTC",
            "budget 30s",
            "may miss",
            json.dumps(EXAMPLES["validated"]["expanded"][0]["argv"]),
        ):
            self.assertIn(part, result.stdout)
        self.assertEqual(result.stderr, "")
        method, path, query, _, body = self.server.calls[0]
        self.assertEqual(
            (method, path, query, body), ("POST", WORKFLOWS + "/validate", {}, validate)
        )
        result = self.invoke(self.validate, EXAMPLES["validated"], machine=True)
        self.assertEqual(json.loads(result.stdout), EXAMPLES["validated"])
        for status, exit_code in ((None, 3), (201, 3), (503, 1), (200, 3)):
            error = self.invoke(self.validate, {}, status=status, exit_code=exit_code, machine=True)
            self.assertNotIn("request_id", json.loads(error.stderr))
            self.assertNotIn("Outcome unknown", error.stderr)
            self.assertNotIn("repo list", error.stderr)
        self.invoke(
            [*self.validate, "--request-id", EXAMPLES["publish"]["request_id"]], exit_code=2
        )
        self.invoke(["--anonymous", *self.validate], exit_code=2)

    def test_publication_matches_fixture_and_exact_utf8_limit(self):
        request_id = EXAMPLES["publish"]["request_id"]
        digest = hashlib.sha256(self.raw).hexdigest()
        cmd = [*self.publish, "--request-id", request_id, "--sha256", digest]
        result = self.invoke(cmd, EXAMPLES["published"], machine=True)
        self.assertEqual(json.loads(result.stderr), dict(request_id=request_id, sha256=digest))
        self.assertEqual(json.loads(result.stdout), EXAMPLES["published"])
        method, path, query, _, body = self.server.calls[0]
        self.assertEqual((method, path, query, body), ("POST", WORKFLOWS, {}, EXAMPLES["publish"]))
        raw = b" \r\n" + self.raw.replace(b"main", "é".encode()) + b"\r\n"
        raw = raw.ljust(16 * 1024, b" ")
        self.path.write_bytes(raw)
        result = self.invoke(self.publish, EXAMPLES["published"])
        self.assertIn(hashlib.sha256(raw).hexdigest(), result.stderr)
        self.assertIn(self.server.calls[0][-1]["request_id"], result.stderr)
        self.assertEqual(self.server.calls[0][-1]["definition"].encode(), raw)
        self.path.write_bytes(raw + b" ")
        self.assertIn("16 KiB", self.invoke(self.publish, exit_code=2).stderr)
        self.invoke(self.validate, exit_code=2)

    def test_retry_after_missing_or_malformed_ack_checks_original_bytes(self):
        for status, reply, exit_code in (
            (None, None, 3),
            (201, {"id": 8}, 3),
            (200, {"id": True}, 3),
            (503, {}, 1),
            (400, None, 1),
        ):
            self.path.write_bytes(self.raw)
            result = self.invoke(
                self.publish, reply, machine=True, status=status, exit_code=exit_code
            )
            notice, error = map(json.loads, result.stderr.splitlines())
            digest = notice["sha256"]
            request_id = notice["request_id"]
            original = self.server.calls[0][-1]
            self.assertEqual(digest, hashlib.sha256(self.raw).hexdigest())
            self.assertIn("--request-id " + request_id, error["detail"])
            self.assertIn("--sha256 " + digest, error["detail"])
            self.assertNotIn("visibility", error["detail"])
            retry = [*self.publish, "--request-id", request_id]
            self.invoke(retry, exit_code=2)
            self.invoke([*retry, "--sha256", digest.upper()], exit_code=2)
            checked = [*retry, "--sha256", digest]
            self.path.write_bytes(self.raw + b"\n")
            self.invoke(checked, exit_code=2)
            self.path.write_bytes(self.raw)
            self.invoke(checked, EXAMPLES["published"])
            self.assertEqual(self.server.calls[0][-1], original)

    def test_invalid_input_never_submitted(self):
        definition = EXAMPLES["workflow"]["definition"]
        command = definition["steps"][0]
        for raw in (
            b"",
            b"\xff",
            b"{}",
            b"[" * 1400,
            self.raw.replace(b'"name":', b'"name":"bad","name":'),
            self.raw.replace(b"30", b"NaN"),
            self.raw.replace(b"30", b"30.0"),
            self.raw.replace(b"30", b"true"),
            self.raw.replace(b"30", b"61"),
            self.raw.replace(b"python3", b"../sh"),
            self.raw.replace(b"main", b"bad..branch"),
            self.raw.replace(b'"interval"', b'"unknown"'),
            self.raw.replace(b"manual", b"pull"),
            self.raw.replace(b"60", b"4"),
            json.dumps(dict(definition, steps=[dict(uses=0)])).encode(),
            json.dumps(
                dict(definition, steps=[dict(command, argv=["/usr/bin/test", "é" * 257])])
            ).encode(),
            json.dumps(dict(definition, steps=[command, command])).encode(),
            json.dumps(
                dict(definition, steps=[dict(command, name=f"s{n}") for n in range(5)])
            ).encode(),
        ):
            with self.subTest(prefix=raw[:40]):
                self.path.write_bytes(raw)
                result = self.invoke(self.publish, exit_code=2)
                self.assertNotIn("Request ID", result.stderr)
        self.path.unlink()
        self.invoke(self.publish, exit_code=2)
        self.path.symlink_to(Path(__file__).resolve())
        self.invoke(self.validate, exit_code=2)

    def test_reused_step_expansion_checked_before_rendering(self):
        self.path.write_text(json.dumps(EXAMPLES["caller"]["definition"]))
        step = EXAMPLES["validated"]["expanded"][0]
        command = dict(step, argv=["/usr/bin/echo", "\u001b[2J"])
        valid = dict(expanded=[command])
        out = self.invoke(self.validate, valid).stdout
        self.assertIn("uses 6", out)
        self.assertIn(r"\u001b[2J", out)
        self.assertNotIn("\x1b", out)
        for expanded in (
            [],
            [step, step],
            [dict(uses=6)],
            [dict(step, seconds=False)],
            [dict(step, name=f"s{n}", seconds=1) for n in range(9)],
            [dict(step, name=f"s{n}", seconds=60) for n in range(3)],
            [dict(step, name=f"s{n}", argv=["/usr/bin/test"] + ["x" * 512] * 16) for n in range(2)],
        ):
            self.invoke(self.validate, dict(expanded=expanded), machine=True, exit_code=3)

    def test_expanded_commands_keep_the_declared_order_around_includes(self):
        definition = EXAMPLES["caller"]["definition"]
        step = EXAMPLES["validated"]["expanded"][0]
        first, last = dict(step, name="prepare"), dict(step, name="finish")
        self.path.write_text(json.dumps(dict(definition, steps=[first, dict(uses=6), last])))
        reply = dict(expanded=[first, step, dict(step, name="lint"), last])
        self.invoke(self.validate, reply)
        for invalid in ([first, last], [first, last, step], [last, step, first]):
            self.invoke(self.validate, dict(expanded=invalid), exit_code=3)
