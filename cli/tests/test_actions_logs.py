import copy
import json
import tempfile

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
NATIVE = json.loads((FIXTURES / "runs.json").read_text())
IDENTITY = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
LOGS = EXAMPLES["logs"]
EMPTY = EXAMPLES["logs_empty"]
ROUTE = REPOS + "/7/actions/runs/51/logs"
READ = ["actions", "run", "logs", "7", "51"]
EVIL = "\x1b[2J\r\u009b\u202e\u2028"
RAW = ("\x1b", "\r", "\u009b", "\u202e", "\u2028")
TIME = LOGS["published_at"]


def document(*chunks, job=103, truncated=None):
    """A log document whose sequence and line numbers follow the server's rules."""
    rows, line = [], 1
    for seq, (phase, ordinal, content, *flag) in enumerate(chunks, start=1):
        count = content.count("\n") + (not content.endswith("\n"))
        rows.append(
            dict(
                seq=seq,
                phase=phase,
                step_ordinal=ordinal,
                line_start=line,
                line_count=count,
                content=content,
                truncated=bool(flag and flag[0]),
            )
        )
        line += count
    return dict(
        run_id=51,
        attempt_number=2,
        job_id=job,
        published_at=TIME,
        expires_at=None,
        truncated=any(row["truncated"] for row in rows) if truncated is None else truncated,
        chunks=rows,
    )


class ActionsLogs(LoopbackCase):
    def get(self, index=0):
        method, url, params, headers, body = self.server.calls[index]
        self.assertEqual(method, "GET")
        self.assertIsNone(body)
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        return url, params

    def assert_inert(self, text):
        for character in RAW:
            self.assertNotIn(character, text)

    def test_reads_the_first_job_or_the_selected_job_and_labels_each_line(self):
        result = self.invoke(READ, LOGS)
        self.assertEqual(self.get(), (ROUTE, {}))
        self.assertEqual(
            result.stdout,
            "\n".join(
                [
                    f"Run 51  attempt 2  job 103  published {TIME}  kept until {TIME}",
                    "Job 103 is the first job of the latest attempt. Choose another with"
                    " --job ROW_ID from gp actions run jobs 7 51.",
                    "Lines 6, labeled L<number> <phase> <step ordinal>.",
                    "L1  setup 1  Preparing workspace",
                    "L2  main 1  one",
                    "L3  main 1  needle [a].*",
                    "L4  main 1  red\\ttab \\u202e end",
                    "L5  main 2  two without newline",
                    "L6  post 1  cleanup needle done",
                ]
            )
            + "\n",
        )
        selected = self.invoke([*READ, "--job", "103"], LOGS)
        self.assertEqual(self.get(), (ROUTE, {"job": ["103"]}))
        self.assertNotIn("first job of the latest attempt", selected.stdout)
        self.assertIn("L6  post 1  cleanup needle done", selected.stdout)

        # --json returns the complete validated document, for the default or a selected job.
        for args in (READ, [*READ, "--job", "103"]):
            with self.subTest(args=args):
                machine = self.invoke(args, LOGS, machine=True)
                self.assertEqual(json.loads(machine.stdout), LOGS)

        empty = self.invoke([*READ, "--job", "107"], EMPTY)
        self.assertIn("No log output was recorded for this job.", empty.stdout)
        self.assertNotIn("Lines", empty.stdout)
        found = self.invoke([*READ, "--job", "107", "--find", "x"], EMPTY)
        self.assertIn("No log output was recorded for this job.", found.stdout)
        self.assertNotIn("No matches", found.stdout)
        self.assertEqual(json.loads(self.invoke(READ, EMPTY, machine=True).stdout), EMPTY)

    def test_literal_search_keeps_context_inside_a_chunk_and_shows_lines_once(self):
        # Regular expression characters match literally; the search is case-sensitive.
        result = self.invoke([*READ, "--find", "needle [a].*", "--context", "1"], LOGS)
        self.assertEqual(self.get(), (ROUTE, {}))
        body = result.stdout.split("ordinal>.\n", 1)[1]
        self.assertEqual(
            body,
            "  L2  main 1  one\n> L3  main 1  needle [a].*\n  L4  main 1  red\\ttab \\u202e end\n",
        )
        # The default context of two stops at the chunk edge: L1 and L5 belong to other steps.
        result = self.invoke([*READ, "--find", "needle"], LOGS)
        body = result.stdout.split("ordinal>.\n", 1)[1]
        self.assertEqual(
            body,
            "  L2  main 1  one\n> L3  main 1  needle [a].*\n  L4  main 1  red\\ttab \\u202e end\n"
            "  --\n> L6  post 1  cleanup needle done\n",
        )
        none = self.invoke([*READ, "--find", "NEEDLE"], LOGS)
        self.assertIn("No matches: none of the 6 lines contains the literal text.", none.stdout)
        self.assertNotIn("L3", none.stdout)
        # Escaped display text is not searched: the original U+202E is.
        self.assertIn("No matches", self.invoke([*READ, "--find", "\\u202e"], LOGS).stdout)
        self.assertIn("> L4", self.invoke([*READ, "--find", "‮"], LOGS).stdout)
        # A needle with LF spans lines inside one chunk but never across chunks.
        spanning = self.invoke([*READ, "--find", "one\nneedle", "--context", "0"], LOGS)
        self.assertIn("> L2  main 1  one\n> L3  main 1  needle [a].*\n", spanning.stdout)
        self.assertNotIn("L4", spanning.stdout)
        across = self.invoke([*READ, "--find", "workspace\none"], LOGS)
        self.assertIn("No matches", across.stdout)

        # Overlapping context ranges merge; each line appears once, in order.
        lines = "".join(f"{'hit' if n in (3, 5, 12) else 'row'} {n}\n" for n in range(1, 16))
        result = self.invoke(
            [*READ, "--find", "hit", "--context", "2"], document(("main", 1, lines))
        )
        body = result.stdout.split("ordinal>.\n", 1)[1].splitlines()
        self.assertEqual(
            body,
            [
                "  L1  main 1  row 1",
                "  L2  main 1  row 2",
                "> L3  main 1  hit 3",
                "  L4  main 1  row 4",
                "> L5  main 1  hit 5",
                "  L6  main 1  row 6",
                "  L7  main 1  row 7",
                "  --",
                "  L10  main 1  row 10",
                "  L11  main 1  row 11",
                "> L12  main 1  hit 12",
                "  L13  main 1  row 13",
                "  L14  main 1  row 14",
            ],
        )
        zero = self.invoke([*READ, "--find", "hit", "--context", "0"], document(("main", 1, lines)))
        self.assertEqual(
            zero.stdout.split("ordinal>.\n", 1)[1].splitlines(),
            ["> L3  main 1  hit 3", "  --", "> L5  main 1  hit 5", "  --", "> L12  main 1  hit 12"],
        )

    def test_search_limit_counts_log_lines_without_gap_separators(self):
        group = "before\n" * 10 + "hit\n" + "after\n" * 10 + "gap\n"
        result = self.invoke(
            [*READ, "--find", "hit", "--context", "10"], document(("main", 1, group * 96))
        )
        body = result.stdout.split("ordinal>.\n", 1)[1].split("Display limit:", 1)[0]
        self.assertEqual(body.count("  --\n"), 95)
        self.assertEqual(body.count("  main 1  "), 2000)
        self.assertIn("gp showed 2000 lines including 95 matching and stopped.", result.stdout)

    def test_terminal_text_and_errors_are_inert(self):
        evil = document(("main", 1, f"before {EVIL}after\n"))
        for args in (READ, [*READ, "--find", "after"]):
            with self.subTest(args=args):
                result = self.invoke(args, evil)
                self.assert_inert(result.stdout)
                self.assertIn("\\x1b[2J\\r\\x9b\\u202e\\u2028after", result.stdout)
        refusal = {"code": "actions_logs_unavailable", "detail": "Not yet " + EVIL}
        result = self.invoke(READ, refusal, status=409, exit_code=1)
        self.assert_inert(result.stderr)

    def test_refusals_explain_unpublished_expired_and_missing_logs(self):
        result = self.invoke(READ, EXAMPLES["logs_unavailable"], status=409, exit_code=1)
        self.assertIn("HTTP 409 actions_logs_unavailable", result.stderr)
        self.assertIn(
            "cleanup is verified. Check the job with gp actions run jobs 7 51.", result.stderr
        )
        self.assertNotIn("Outcome unknown", result.stderr)
        result = self.invoke(
            [*READ, "--job", "105"], EXAMPLES["logs_expired"], status=410, exit_code=1
        )
        self.assertEqual(self.get(), (ROUTE, {"job": ["105"]}))
        self.assertIn("HTTP 410 actions_logs_expired", result.stderr)
        self.assertIn("Job and step results remain in gp actions run jobs 7 51.", result.stderr)
        # A refused selection is reported; gp never reads another job instead.
        result = self.invoke(
            [*READ, "--job", "101"], EXAMPLES["not_found"], status=404, exit_code=1
        )
        self.assertIn(
            "job row ID from the latest attempt in gp actions run jobs 7 51", result.stderr
        )
        self.assertIn("never reads another job instead", result.stderr)
        # Without --job, a 404 means the run ID or an older server.
        result = self.invoke(READ, EXAMPLES["not_found"], status=404, exit_code=1)
        self.assertIn("not the #N run number", result.stderr)
        self.assertIn("older server", result.stderr)
        result = self.invoke(READ, EXAMPLES["repository_not_found"], status=404, exit_code=1)
        self.assertIn("Check the repository ID and your membership", result.stderr)
        result = self.invoke(READ, EXAMPLES["forbidden"], status=403, exit_code=1)
        self.assertIn("Reading Actions logs needs repository membership.", result.stderr)
        for status in (500, 503):
            with self.subTest(status=status):
                result = self.invoke(READ, {"code": "x", "detail": "y"}, status=status, exit_code=1)
                self.assertNotIn("Outcome unknown", result.stderr)
        result = self.invoke(READ, status=None, exit_code=3)
        self.assertIn("transport_error", result.stderr)
        machine = self.invoke(READ, EXAMPLES["logs_expired"], status=410, exit_code=1, machine=True)
        self.assertEqual(json.loads(machine.stderr)["code"], "actions_logs_expired")

    def test_every_chunk_is_checked_before_anything_is_printed(self):
        def changed(edit, base=LOGS):
            reply = copy.deepcopy(base)
            edit(reply)
            return reply

        cases = {
            "other run": changed(lambda d: d.update(run_id=52)),
            "other job": changed(lambda d: d.update(job_id=104)),
            "attempt zero": changed(lambda d: d.update(attempt_number=0)),
            "boolean job": changed(lambda d: d.update(job_id=True)),
            "unpublished": changed(lambda d: d.update(published_at=None)),
            "bad expiry": changed(lambda d: d.update(expires_at="tomorrow")),
            "missing field": changed(lambda d: d.pop("expires_at")),
            "extra field": changed(lambda d: d.update(attempt=2)),
            "chunks object": changed(lambda d: d.update(chunks={})),
            "sequence from 2": changed(lambda d: [c.update(seq=c["seq"] + 1) for c in d["chunks"]]),
            "sequence repeat": changed(lambda d: d["chunks"][1].update(seq=1)),
            "line gap": changed(lambda d: d["chunks"][3].update(line_start=7)),
            "first line": changed(
                lambda d: [c.update(line_start=c["line_start"] + 1) for c in d["chunks"]]
            ),
            "line count": changed(lambda d: d["chunks"][1].update(line_count=4)),
            "huge line count": changed(lambda d: d["chunks"][3].update(line_count=10**17)),
            # A later chunk is malformed: nothing from the earlier chunks may be printed.
            "last phase": changed(lambda d: d["chunks"][3].update(phase="later")),
            "last ordinal": changed(lambda d: d["chunks"][3].update(step_ordinal=-1)),
            "last content": changed(lambda d: d["chunks"][3].update(content=7)),
            "empty content": changed(lambda d: d["chunks"][3].update(content="", line_count=1)),
            "chunk flag type": changed(lambda d: d["chunks"][3].update(truncated=0)),
            "summary flag": changed(lambda d: d.update(truncated=True)),
            "chunk flag only": changed(lambda d: d["chunks"][3].update(truncated=True)),
            "chunk extra": changed(lambda d: d["chunks"][0].update(text="x")),
            "native log": NATIVE["log"],
        }
        for name, reply in cases.items():
            with self.subTest(name=name):
                result = self.invoke([*READ, "--job", "103"], reply, exit_code=3)
                self.assertIn("invalid_response", result.stderr)
                self.assertIn("Nothing was printed", result.stderr)
        self.invoke(READ, b"[", exit_code=3)
        self.invoke(READ, [], exit_code=3)

    def test_long_logs_keep_terminal_output_bounded(self):
        many = document(("main", 1, "x\n" * 300_000), ("post", 1, "tail\n"))
        result = self.invoke(READ, many)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[2], "Lines 300001, labeled L<number> <phase> <step ordinal>.")
        self.assertEqual(lines[3], "L1  main 1  x")
        self.assertEqual(lines[2002], "L2000  main 1  x")
        self.assertEqual(
            lines[2003],
            "Display limit: gp showed the first 2000 of 300001 lines and stopped."
            " gp --json actions run logs 7 51 returns the complete log.",
        )
        self.assertEqual(len(lines), 2004)
        self.assertNotIn("Server truncation", result.stdout)

        # Matches stop at 200; the client limit is separate from the server's truncation.
        truncated = document(
            ("main", 1, "x\n" * 300_000 + "[log truncated: exceeded job log byte limit]\n", True)
        )
        result = self.invoke([*READ, "--job", "103", "--find", "x", "--context", "0"], truncated)
        lines = result.stdout.splitlines()
        self.assertEqual(sum(line.startswith("> L") for line in lines), 200)
        self.assertIn(
            "Display limit: gp showed 200 lines including 200 matching and stopped."
            " gp --json actions run logs 7 51 --job 103 returns the complete log.",
            result.stdout,
        )
        self.assertIn("Server truncation:", result.stdout)
        self.assertLess(
            result.stdout.index("Display limit"), result.stdout.index("Server truncation")
        )
        # A late match in many lines is found and numbered from the server's line count.
        late = document(("main", 1, "x\n" * 300_000 + "needle\n"))
        result = self.invoke([*READ, "--find", "needle", "--context", "1"], late)
        self.assertIn("  L300000  main 1  x\n> L300001  main 1  needle\n", result.stdout)

        # One very long line is clipped for display and reported; --json keeps it whole.
        wide = document(("main", 1, "a" * 500_000 + "needle" + "b" * 500_000))
        result = self.invoke([*READ, "--find", "needle"], wide)
        self.assertIn("> L1  main 1  " + "a" * 1000 + "…\n", result.stdout)
        self.assertIn("Display limit: lines over 1000 characters end with …", result.stdout)
        self.assertLess(len(result.stdout), 3000)
        machine = self.invoke(READ, wide, machine=True)
        self.assertEqual(json.loads(machine.stdout), wide)

    def test_named_account_is_verified_before_the_single_read(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", IDENTITY["user"], "--origin", self.origin],
            IDENTITY,
            **env,
        )
        long = document(("main", 1, "x\n" * 2001))
        result = self.invoke(
            ["--account", "WORK", *READ, "--job", "103"],
            IDENTITY,
            followups=[(200, long)],
            calls=2,
            **env,
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertEqual(self.get(1), (ROUTE, {"job": ["103"]}))
        self.assertIn("gp --account WORK --json actions run logs 7 51 --job 103", result.stdout)
        result = self.invoke(
            ["--account", "WORK", *READ], IDENTITY, followups=[(200, LOGS)], calls=2, **env
        )
        self.assertIn("--job ROW_ID from gp --account WORK actions run jobs 7 51.", result.stdout)
        denied = self.invoke(
            ["--account", "WORK", *READ],
            IDENTITY,
            followups=[(409, EXAMPLES["logs_unavailable"])],
            calls=2,
            exit_code=1,
            **env,
        )
        self.assertIn("gp --account WORK actions run jobs 7 51", denied.stderr)

    def test_arguments_and_credentials_are_strict(self):
        for args in (
            ["actions", "run", "logs", "7"],
            [*READ, "52"],
            [*READ, "--job", "0"],
            [*READ, "--job", "01"],
            [*READ, "--job", "1" * 19],
            [*READ, "--job", "103", "--job", "104"],
            [*READ, "--find", ""],
            [*READ, "--find", "x" * 201],
            [*READ, "--find", "x", "--context", "11"],
            [*READ, "--find", "x", "--context", "-1"],
            [*READ, "--context", "2"],
            [*READ, "--step", "1"],
            [*READ, "--before", "5"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        for args in ([*READ, "--find", "x"], [*READ, "--find", "x", "--context", "1"]):
            with self.subTest(args=args):
                result = self.invoke(args, exit_code=2, machine=True)
                self.assertIn("--json returns the complete log of the job", result.stderr)
        self.assertIn(
            "--context needs --find", self.invoke([*READ, "--context", "0"], exit_code=2).stderr
        )
        self.invoke([*READ, "--find", "x" * 200], LOGS)
        self.assertIn(
            "--anonymous is only available for public reads",
            self.invoke(["--anonymous", *READ], exit_code=2).stderr,
        )
        for token, message in (
            ("run_" + "a" * 43, "dispatch token can only be used with workflow dispatch"),
            ("pkg_" + "a" * 43, "package token can only be used with package commands"),
        ):
            with self.subTest(token=token[:4]):
                result = self.invoke(READ, exit_code=2, GIT_PLATFORM_TOKEN=token)
                self.assertIn(message, result.stderr)
                self.assertNotIn(token, result.stderr)

    def test_native_run_logs_keep_their_route_and_checks(self):
        native = NATIVE["log"]
        self.invoke(["run", "logs", "7", "51"], native)
        self.assertEqual(self.get()[0], REPOS + "/7/automation/runs/51/log")
        self.invoke(["run", "logs", "7", "51"], LOGS, exit_code=3)
        self.assertEqual(self.get()[0], REPOS + "/7/automation/runs/51/log")
        self.invoke(["run", "logs", "7", "51", "--job", "103"], exit_code=2)
        self.invoke(["run", "logs", "7", "51", "--step", "1", "--find", "x"], native)
        self.invoke(READ, native, exit_code=3)
        self.assertEqual(self.get()[0], ROUTE)
