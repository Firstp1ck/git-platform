import copy
import json
import tempfile

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
NATIVE = json.loads((FIXTURES / "runs.json").read_text())
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
PAGE = EXAMPLES["runs"]
DETAIL = EXAMPLES["run"]
EMPTY = EXAMPLES["runs_empty"]
RUNS = REPOS + "/7/actions/runs"
ROUTE = RUNS + "/51"
LIST = ["actions", "run", "list", "7"]
SHOW = ["actions", "run", "show", "7", "51"]
JOBS = ["actions", "run", "jobs", "7", "51"]
# The example records a real step output; terminal summaries must never print it.
OUTPUT_VALUE = "step-output-value-3b9e"
EVIL = "\x1b[2J\r\u009b‮ "
RAW = ("\x1b", "\r", "\u009b", "‮", " ")


def detail(**fields):
    reply = copy.deepcopy(DETAIL)
    reply.update(fields)
    return reply


def with_attempt(reply, **fields):
    reply["latest_attempt"].update(fields)
    for key in ("status", "reason"):
        if key in fields:
            reply[key] = fields[key]
            reply["attempts"][0][key] = fields[key]
    return reply


def job_row(job_id, row_id, **fields):
    row = copy.deepcopy(DETAIL["latest_attempt"]["jobs"][2])
    row.update(id=row_id, job_id=job_id, name=job_id, matrix_key="", **fields)
    return row


class ActionsRuns(LoopbackCase):
    def get(self, index=0):
        method, url, params, headers, body = self.server.calls[index]
        self.assertEqual(method, "GET")
        self.assertIsNone(body)
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        return url, params

    def assert_inert(self, text):
        for character in RAW:
            self.assertNotIn(character, text)

    def test_list_reads_one_page_newest_first_and_prints_the_cursor(self):
        result = self.invoke(LIST, PAGE)
        self.assertEqual(self.get(), (RUNS, {}))
        lines = result.stdout.splitlines()
        self.assertEqual(
            lines[0],
            "53  #3  rejected (approval_fingerprint_mismatch)  repository_dispatch  "
            + "6" * 40
            + "  attempts 1  .github/workflows/inspect.yml",
        )
        self.assertTrue(
            lines[2].startswith("51  #1  waiting (waiting_for_jobs)  workflow_dispatch")
        )
        self.assertIn("attempts 2", lines[2])
        self.assertIn("#N is the repository's run number", result.stdout)
        self.assertIn("gp actions run show 7 RUN", result.stdout)
        self.assertNotIn("Next page", result.stdout)
        self.assertNotIn(OUTPUT_VALUE, result.stdout)
        self.assertNotIn("refs/heads/main", result.stdout)

        machine = self.invoke(LIST, PAGE, machine=True)
        self.assertEqual(json.loads(machine.stdout), PAGE)

        # A full page names the next cursor; the cursor is sent as given.
        more = copy.deepcopy(PAGE)
        more["next"] = 51
        result = self.invoke([*LIST, "--before", "60"], more)
        self.assertEqual(self.get(), (RUNS, {"before": ["60"]}))
        self.assertIn("Next page: gp actions run list 7 --before 51", result.stdout)

        self.assertEqual(self.invoke(LIST, EMPTY).stdout, "No Actions runs.\n")
        older = self.invoke([*LIST, "--before", "51"], EMPTY)
        self.assertEqual(older.stdout, "No older Actions runs.\n")
        self.assertEqual(self.get(), (RUNS, {"before": ["51"]}))
        self.assertEqual(json.loads(self.invoke(LIST, EMPTY, machine=True).stdout), EMPTY)

    def test_show_and_jobs_read_the_same_detail_document(self):
        show = self.invoke(SHOW, DETAIL)
        self.assertEqual(self.get(), (ROUTE, {}))
        for part in (
            "Run 51 (#1): .github/workflows/inspect.yml",
            f"Event workflow_dispatch at commit {'5' * 40}",
            "Status waiting (waiting_for_jobs)  attempts 2",
            "Latest attempt 2  admission 10  manual",
            "Started by alex; this attempt was requested by lab",
            "Policy 20 version 1  engine m4-rust-worker-v1",
            "Jobs 4: 2 waiting, 1 succeeded, 1 skipped, 2 reused",
            '  105  test  matrix 000:{"os":"linux"}  waiting (queued)',
            "Job details: gp actions run jobs 7 51",
            "  2  admission 10  waiting (waiting_for_jobs)",
            "  1  admission 9  failed (step_failed)",
            "Input and step output values are omitted here",
        ):
            self.assertIn(part, show.stdout)
        jobs = self.invoke(JOBS, DETAIL)
        self.assertEqual(self.get(), (ROUTE, {}))
        for part in (
            "Attempt 2 of 2  admission 10",
            "  103  build  succeeded success (completed)",
            "runs-on ubuntu-latest  logs available  reused from job 101",
            "main 1  Greet  completed  outcome success  conclusion success  exit 0  outputs 1",
            "main 2  Never  skipped  outcome skipped  conclusion skipped",
            "  104  skipped  skipped skipped (condition_false)",
            '  106  test  “test (bsd)”  matrix 001:{"os":"bsd"}  waiting (queued)',
            "logs not published",
            "Steps none recorded",
        ):
            self.assertIn(part, jobs.stdout)
        for result in (show, jobs):
            self.assertNotIn(OUTPUT_VALUE, result.stdout)
        # Both commands return the identical, complete API document with --json.
        for args in (SHOW, JOBS):
            with self.subTest(args=args):
                machine = self.invoke(args, DETAIL, machine=True)
                self.assertEqual(json.loads(machine.stdout), DETAIL)
                self.assertIn(OUTPUT_VALUE, machine.stdout)

    def test_automatic_rejected_and_attemptless_runs_explain_missing_jobs(self):
        rejected, automatic, _ = PAGE["items"]
        show = ["actions", "run", "show", "7"]
        result = self.invoke([*show, "53"], rejected)
        self.assertIn(
            "Jobs none: admission was rejected (approval_fingerprint_mismatch), so no jobs were"
            " created.",
            result.stdout,
        )
        self.assertIn("No approved policy", result.stdout)
        self.assertIn("Inputs 3: action, event_id, ref", result.stdout)
        self.assertNotIn("refs/heads/main", result.stdout)
        self.assertIn(
            "Jobs none: admission was rejected",
            self.invoke(["actions", "run", "jobs", "7", "53"], rejected).stdout,
        )
        result = self.invoke([*show, "52"], automatic)
        self.assertIn("Latest attempt 1  admission 11  automatic", result.stdout)
        self.assertIn("Started by lab", result.stdout)
        self.assertIn("  107  build  waiting (queued)", result.stdout)

        # An approved fork run acts for the approving member while the owner triggers it.
        fork = with_attempt(copy.deepcopy(automatic), actor="alex")
        self.assertIn("Acts for alex; recorded for lab", self.invoke([*show, "52"], fork).stdout)

        pending = with_attempt(detail(), status="pending", reason="concurrency_pending", jobs=[])
        result = self.invoke(SHOW, pending)
        self.assertIn(
            "Jobs none created yet: the attempt is pending (concurrency_pending).", result.stdout
        )
        result = self.invoke(JOBS, pending)
        self.assertIn("Jobs none created yet", result.stdout)

        bare = detail(
            status="rejected", reason="", attempt_count=0, latest_attempt=None, attempts=[]
        )
        for args in (SHOW, JOBS):
            with self.subTest(args=args):
                result = self.invoke(args, bare)
                self.assertIn("the server recorded no attempt for this run", result.stdout)

    def test_long_lists_are_bounded_with_guidance_and_checked_in_full(self):
        jobs = [job_row(f"job{n:03}", 200 + n) for n in range(150)]
        steps = [
            dict(DETAIL["latest_attempt"]["jobs"][0]["steps"][0], ordinal=n, outputs={})
            for n in range(1, 41)
        ]
        jobs[0].update(claim_generation=1, steps=steps)
        diagnostics = [{"code": f"code{n}", "reason": "bad"} for n in range(12)]
        reply = with_attempt(
            detail(), jobs=jobs, diagnostics=diagnostics, inputs={f"in{n:02}": n for n in range(25)}
        )
        result = self.invoke(JOBS, reply)
        self.assertIn("job099", result.stdout)
        self.assertNotIn("job100", result.stdout)
        self.assertIn("  50 more; see gp --json actions run jobs 7 51", result.stdout)
        self.assertIn("    10 more; see gp --json actions run jobs 7 51", result.stdout)
        show = self.invoke(SHOW, reply).stdout
        self.assertIn("Jobs 150: 150 waiting", show)
        self.assertIn("  130 more; see gp --json actions run show 7 51", show)
        self.assertIn("Diagnostics 12", show)
        self.assertIn("  2 more; see gp --json actions run show 7 51", show)
        self.assertIn("Inputs 25: in00", show)
        self.assertIn("(5 more)", show)
        # A malformed row beyond the display limit still fails the read.
        jobs[149]["status"] = "done"
        self.invoke(JOBS, reply, exit_code=3)

    def test_terminal_text_is_inert(self):
        reply = detail(path=".github/workflows/" + EVIL + ".yml", event_name="push" + EVIL)
        attempt = reply["latest_attempt"]
        attempt.update(diagnostics=[{"code": EVIL, "reason": EVIL}], inputs={EVIL: EVIL})
        jobs = attempt["jobs"]
        jobs[0].update(name=EVIL, reason=EVIL)
        jobs[0]["steps"][0].update(name=EVIL, outcome=EVIL)
        jobs[2].update(matrix_key=EVIL, call_path=EVIL, job_id="j" + EVIL)
        for args in (SHOW, JOBS):
            with self.subTest(args=args):
                result = self.invoke(args, reply)
                self.assert_inert(result.stdout)
                self.assertIn("\\x1b[2J\\r\\x9b\\u202e\\u2028", result.stdout)
        page = copy.deepcopy(PAGE)
        page["items"][0]["path"] = EVIL
        self.invoke(LIST, page, exit_code=3)
        page["items"][0]["path"] = reply["path"]
        listing = self.invoke(LIST, page).stdout
        self.assert_inert(listing)
        self.assertIn("\\x1b[2J\\r\\x9b\\u202e\\u2028", listing)
        problem = {"code": "not_found", "detail": EVIL}
        self.assert_inert(self.invoke(SHOW, problem, status=404, exit_code=1).stderr)

    def test_malformed_and_inconsistent_documents_fail_before_printing(self):
        def run(change):
            reply = copy.deepcopy(DETAIL)
            change(reply)
            return reply

        latest = lambda reply: reply["latest_attempt"]  # noqa: E731
        job = lambda reply, n=0: reply["latest_attempt"]["jobs"][n]  # noqa: E731
        cases = {
            "other run": run(lambda r: r.update(id=52)),
            "run status differs from latest": run(lambda r: r.update(status="failed")),
            "summary differs from latest": run(lambda r: r["attempts"][0].update(admission_id=99)),
            "attempt count": run(lambda r: r.update(attempt_count=3)),
            "count exceeds supplied history": run(lambda r: r.update(attempt_count=2**53 - 1)),
            "attempt gap": run(lambda r: r["attempts"][1].update(attempt_number=3)),
            "history order": run(lambda r: r["attempts"].reverse()),
            "duplicate admission": run(lambda r: r["attempts"][1].update(admission_id=10)),
            "missing latest": run(lambda r: r.update(latest_attempt=None)),
            "bool id": run(lambda r: r.update(id=True)),
            "string number": run(lambda r: r.update(number="1")),
            "extra field": run(lambda r: r.update(url="x")),
            "missing field": run(lambda r: r.pop("event_name")),
            "unknown status": run(lambda r: r.update(status="done")),
            "upper commit": run(lambda r: r.update(source_commit="A" * 40)),
            "NUL path": run(lambda r: r.update(path="a\0b")),
            "unrelated path": run(lambda r: r.update(path="docs/inspect.yml")),
            "path byte limit": run(
                lambda r: r.update(path=".github/workflows/" + "é" * 120 + ".yml")
            ),
            "local time": run(lambda r: r.update(created_at="2026-12-17T11:00:00+01:00")),
            "unknown trigger": run(lambda r: latest(r).update(trigger_kind="api")),
            "policy without version": run(lambda r: latest(r).update(policy_version=None)),
            "admitted without policy": run(
                lambda r: latest(r).update(policy_id=None, policy_version=None)
            ),
            "input values only": run(lambda r: latest(r).update(inputs=["x"])),
            "diagnostic text": run(lambda r: latest(r).update(diagnostics=["bad"])),
            "jobs unordered": run(lambda r: latest(r)["jobs"].reverse()),
            "duplicate job identity": run(
                lambda r: job(r, 3).update(matrix_key=job(r, 2)["matrix_key"])
            ),
            "reuse in own attempt": run(lambda r: job(r).update(reused_from=job(r, 1)["id"])),
            "reuse of a later row": run(lambda r: job(r).update(reused_from=job(r)["id"] + 1)),
            "reuse of unfinished row": run(lambda r: job(r).update(status="running")),
            "reuse on first attempt": run(
                lambda r: (
                    latest(r).update(attempt_number=1),
                    r.update(attempt_count=1, attempts=r["attempts"][:1]),
                    r["attempts"][0].update(attempt_number=1),
                )
            ),
            "logs both": run(lambda r: job(r).update(logs_expired=True)),
            "logs unpublished": run(lambda r: job(r).update(published_at=None)),
            "steps without claim": run(lambda r: job(r).update(claim_generation=0)),
            "blank name": run(lambda r: job(r).update(name="")),
            "invalid digest": run(lambda r: job(r).update(job_digest="g" * 64)),
            "matrix too long": run(lambda r: job(r).update(matrix_key="m" * 129)),
            "step phase": run(lambda r: job(r)["steps"][0].update(phase="later")),
            "step identity": run(lambda r: job(r)["steps"][0].update(step_id=42)),
            "step zero": run(lambda r: job(r)["steps"][0].update(ordinal=0)),
            "steps unordered": run(lambda r: job(r)["steps"].reverse()),
            "step exit text": run(lambda r: job(r)["steps"][0].update(exit_code="0")),
            "step outputs list": run(lambda r: job(r)["steps"][0].update(outputs=[])),
        }
        for name, reply in cases.items():
            with self.subTest(case=name):
                result = self.invoke(SHOW, reply, exit_code=3)
                self.assertIn("invalid_response", result.stderr)
                self.assertIn("Nothing was printed.", result.stderr)
                self.assertNotIn("Outcome unknown", result.stderr)
                self.invoke(JOBS, reply, exit_code=3, machine=True)

        def paged(change, before=None):
            reply = copy.deepcopy(PAGE)
            change(reply)
            return reply, ([*LIST, "--before", str(before)] if before else LIST)

        pages = {
            "malformed later row": paged(
                lambda p: p["items"][2]["latest_attempt"]["jobs"][3].update(steps=[{}])
            ),
            "cursor not last ID": paged(lambda p: p.update(next=52)),
            "cursor on empty page": paged(lambda p: p.update(items=[], next=5)),
            "cursor zero": paged(lambda p: p.update(next=0)),
            "not newest first": paged(lambda p: p["items"].reverse()),
            "row at the cursor": paged(lambda p: None, before=53),
            "duplicate run number": paged(lambda p: p["items"][1].update(number=3)),
            "extra page field": paged(lambda p: p.update(total=3)),
            "items not a list": paged(lambda p: p.update(items={})),
            "over a page": paged(lambda p: p.update(items=p["items"] * 17)),
        }
        for name, (reply, args) in pages.items():
            with self.subTest(case=name):
                result = self.invoke(args, reply, exit_code=3)
                self.assertIn("Nothing was printed.", result.stderr)
        self.invoke(SHOW, b"{", exit_code=3)
        self.invoke(SHOW, b'{"id": 51, "id": 51}', exit_code=3)

    def test_refusals_explain_ids_access_and_older_servers_without_retrying(self):
        result = self.invoke(SHOW, EXAMPLES["not_found"], status=404, exit_code=1)
        self.assertIn("Use the numeric run ID from gp actions run list 7", result.stderr)
        self.assertIn("not the #N run number", result.stderr)
        self.assertIn("An older server may not support reading Actions runs.", result.stderr)
        result = self.invoke(LIST, EXAMPLES["not_found"], status=404, exit_code=1)
        self.assertIn("Check the repository ID with gp repo show 7.", result.stderr)
        self.assertIn("An older server may not support reading Actions runs.", result.stderr)
        result = self.invoke(JOBS, EXAMPLES["repository_not_found"], status=404, exit_code=1)
        self.assertIn("repository_not_found", result.stderr)
        self.assertIn(
            "Check the repository ID and your membership with gp repo list.", result.stderr
        )
        result = self.invoke(SHOW, EXAMPLES["forbidden"], status=403, exit_code=1)
        self.assertIn("Reading Actions runs needs repository membership.", result.stderr)
        for status in (401, 500, 503):
            with self.subTest(status=status):
                result = self.invoke(LIST, {"code": "x", "detail": "y"}, status=status, exit_code=1)
                self.assertNotIn("Outcome unknown", result.stderr)
                self.assertNotIn("request ID", result.stderr.lower())
        result = self.invoke(SHOW, status=None, exit_code=3)
        self.assertIn("transport_error", result.stderr)
        self.assertNotIn("Outcome unknown", result.stderr)
        self.assertIn("redirect", self.invoke(SHOW, {}, status=302, exit_code=1).stderr)
        machine = self.invoke(SHOW, EXAMPLES["not_found"], status=404, exit_code=1, machine=True)
        self.assertEqual(json.loads(machine.stderr)["code"], "not_found")

    def test_named_account_is_verified_before_the_single_read(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        more = copy.deepcopy(PAGE)
        more["next"] = 51
        result = self.invoke(
            ["--account", "WORK", *LIST], IDENTITY, followups=[(200, more)], calls=2, **env
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertEqual(self.get(1), (RUNS, {}))
        self.assertIn("Next page: gp --account WORK actions run list 7 --before 51", result.stdout)
        self.assertIn("gp --account WORK actions run show 7 RUN", result.stdout)
        result = self.invoke(
            ["--account", "WORK", *SHOW], IDENTITY, followups=[(200, DETAIL)], calls=2, **env
        )
        self.assertEqual(self.get(1), (ROUTE, {}))
        self.assertIn("Job details: gp --account WORK actions run jobs 7 51", result.stdout)
        denied = self.invoke(
            ["--account", "WORK", *SHOW],
            IDENTITY,
            followups=[(404, EXAMPLES["not_found"])],
            calls=2,
            exit_code=1,
            **env,
        )
        self.assertIn("gp --account WORK actions run list 7", denied.stderr)

    def test_arguments_and_credentials_are_strict(self):
        for args in (
            ["actions", "run", "show", "7"],
            ["actions", "run", "show", "7", "0"],
            ["actions", "run", "show", "7", "01"],
            ["actions", "run", "show", "7", "#1"],
            ["actions", "run", "show", "7", "abc"],
            ["actions", "run", "jobs", "7", "1" * 19],
            ["actions", "run", "show", "x", "51"],
            [*SHOW, "52"],
            [*SHOW, "--before", "5"],
            [*LIST, "--before", "0"],
            [*LIST, "--before", "abc"],
            [*LIST, "51"],
            ["actions", "run", "logs", "7", "51", "--find", ""],
            ["actions", "run", "rerun", "7"],
            ["actions", "run", "cancel", "7", "0"],
            ["actions", "run", "cancel", "7", "51", "--failed"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        self.assertIn(
            "--anonymous is only available for public reads",
            self.invoke(["--anonymous", *SHOW], exit_code=2).stderr,
        )
        for token, message in (
            ("run_" + "a" * 43, "dispatch token can only be used with workflow dispatch"),
            ("pkg_" + "a" * 43, "package token can only be used with package commands"),
        ):
            with self.subTest(token=token[:4]):
                result = self.invoke(LIST, exit_code=2, GIT_PLATFORM_TOKEN=token)
                self.assertIn(message, result.stderr)
                self.assertNotIn(token, result.stderr)

    def test_native_run_commands_keep_their_routes_and_checks(self):
        native = NATIVE["run"]
        self.invoke(["run", "show", "7", str(native["id"])], native)
        self.assertEqual(self.get(), (f"{REPOS}/7/automation/runs/{native['id']}", {}))
        self.invoke(["run", "show", "7", "51"], DETAIL, exit_code=3)
        self.assertEqual(self.get()[0], REPOS + "/7/automation/runs/51")
        self.invoke(["actions", "run", "show", "7", str(native["id"])], native, exit_code=3)
        self.assertEqual(self.get()[0], f"{RUNS}/{native['id']}")
        self.invoke(["run", "list", "7"], NATIVE["runs"])
        self.assertEqual(self.get()[0], REPOS + "/7/automation/runs")
        self.invoke(LIST, NATIVE["runs"], exit_code=3)
