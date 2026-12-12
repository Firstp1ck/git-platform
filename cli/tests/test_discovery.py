import json
import shlex
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "discovery.json").read_text())
BRANCHES = json.loads((FIXTURES / "responses.json").read_text())["branches"]
REPO = REPOS + "/8"
GUEST = EXAMPLES["guest_resolve"]
PRIVATE = EXAMPLES["profile_repos"]["items"][0]
RESOLVE = ["repo", "resolve", "lab/old-name"]
SOCIAL = ["repo", "social", "8"]
STAR = ["repo", "star", "8"]
GAZERS = ["repo", "stargazers", "8"]
RENAME = ["repo", "rename", "8", "relay-core"]
FORK = ["repo", "fork", "8", "retry-work"]
PENDING = ["repo", "pending-forks"]
CANCEL = ["repo", "cancel-fork", "20", "--confirm", "previous-work"]
BIO = ["profile", "edit", "--bio", ""]
PROFILE = ["profile", "show", "alex"]
PROFILE_REPOS = ["profile", "repos", "alex"]
CONTRIBUTIONS = ["profile", "activity", "alex"]
PROJECT = ["project", "show", "8", "15"]
CREATE = ["project", "create", "8", "--name", "Client reliability"]
MOVE = ["project", "move", "8", "15", "issue", "1", "active"]
SYMBOL = ["code-search", "--mode", "symbol", "--query", "retry_delay"]
REGEX = ["--anonymous", "code-search", "--mode", "regex", "--query", "^$"]
SYMBOLS = EXAMPLES["symbols"]
PAGE = EXAMPLES["regex_page"]
ACK = {"ok": True}


class DiscoveryTests(LoopbackCase):
    def test_public_reads_without_credentials_and_canonical_alias(self):
        for args, path, response in (
            (RESOLVE, "/api/v1/resolve/lab/old-name", GUEST),
            (SOCIAL, REPO + "/social", EXAMPLES["guest_social"]),
            (PROFILE, "/api/v1/people/alex", EXAMPLES["profile"]),
            (
                ["profile", "repos", "lab"],
                "/api/v1/people/lab/repos",
                dict(items=[GUEST], next=None),
            ),
            (CONTRIBUTIONS, "/api/v1/people/alex/activity", EXAMPLES["activity"]),
            (["project", "list", "8"], REPO + "/projects", EXAMPLES["projects"]),
            (PROJECT, REPO + "/projects/15", EXAMPLES["project"]),
            (REGEX[1:], "/api/v1/search/code", PAGE),
        ):
            with self.subTest(args=args):
                result = self.invoke(
                    ["--anonymous", *args], response, machine=True, GIT_PLATFORM_TOKEN="bad\nheader"
                )
                self.assertEqual(json.loads(result.stdout), response)
                method, target, _, headers, body = self.server.calls[0]
                self.assertEqual((method, target, body), ("GET", path, None))
                self.assertNotIn("Authorization", headers)
                self.assertNotIn("Cookie", headers)
                self.invoke(args, GIT_PLATFORM_TOKEN=None, exit_code=2)
        self.assertIn("8  lab/example", self.invoke(["--anonymous", *RESOLVE], GUEST).stdout)
        self.assertIn("reader (read-only)", self.invoke(RESOLVE, EXAMPLES["scoped_resolve"]).stdout)
        denied = dict(code="invalid_credentials", detail="Invalid credentials.")
        error = self.invoke(RESOLVE, denied, status=401, machine=True, exit_code=1)
        self.assertEqual(json.loads(error.stderr), dict(denied, status=401))
        self.assertEqual(self.server.calls[0][3]["Authorization"], "Bearer " + TOKEN)

    def test_anonymous_account_and_member_commands_rejected_locally(self):
        for args in (
            RENAME,
            FORK,
            PENDING,
            CANCEL,
            STAR,
            ["repo", "unstar", "8"],
            GAZERS,
            ["starred"],
            ["activity"],
            BIO,
            CREATE,
            MOVE,
        ):
            with self.subTest(args=args):
                self.invoke(["--anonymous", *args], exit_code=2)

    def test_explore_literal_filters_and_repeatable_page_command(self):
        for query in (" lab / example ", "-test", "a'\"$(pwd)&+#", "z" * 129):
            args = ["--anonymous", "explore", "--query=" + query, "--kind", "original"]
            output = self.invoke(args, dict(items=[GUEST], next=8)).stdout
            self.assertEqual(self.server.calls[0][2], dict(q=[query], kind=["original"]))
            repeat = shlex.split(output.split("Next page: ")[1])
            self.assertEqual(repeat, ["gp", *args, "--before", "8"])
            self.invoke(repeat[1:], dict(items=[], next=None))
            self.assertEqual(
                self.server.calls[0][2], dict(q=[query], kind=["original"], before=["8"])
            )
        for kind in ("all", "fork"):
            self.invoke(["explore", "--kind", kind], dict(items=[], next=None))
            self.assertEqual(self.server.calls[0][2], dict(kind=[kind]))

    def test_social_uses_actual_capabilities_and_readable_provenance(self):
        for args, key, state, star, fork in (
            (SOCIAL, "social", "starred", "yes", "yes"),
            (["--anonymous", *SOCIAL], "guest_social", "not starred", "no", "no"),
            (SOCIAL, "scoped_social", "starred", "no", "no"),
            (["repo", "social", "9"], "hidden_source", "not starred", "yes", "no"),
            (["repo", "social", "9"], "public_fork_hidden_source", "not starred", "yes", "yes"),
        ):
            data = EXAMPLES[key]
            output = self.invoke(args, data).stdout
            self.assertIn(f"Stars: {data['stars']}  {state}", output)
            self.assertIn(f"Can star: {star}  Can fork: {fork}", output)
            self.assertNotIn("Source", output)
            self.assertNotIn("upstream", output)
            self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
        origin = EXAMPLES["fork_social"]
        output = self.invoke(["repo", "social", "9"], origin).stdout
        self.assertIn("visitor (can request access)", output)
        self.assertIn("git remote add upstream " + GUEST["clone_url"], output)
        denied = self.invoke(GAZERS, EXAMPLES["visitor_stargazers_error"], status=403, exit_code=1)
        self.assertIn("gp repo show 8", denied.stderr)

    def test_personal_and_member_pages(self):
        for args, path, key, expected in (
            (PENDING, "/api/v1/account/forks", "pending_forks", "previous-work"),
            (GAZERS, REPO + "/stargazers", "stargazers", "42  alex"),
            (["starred"], "/api/v1/starred", "profile_repos", "9  alex/example"),
            (["activity"], "/api/v1/activity", "activity", "PR #1 thread 5"),
            (PROFILE_REPOS, "/api/v1/people/alex/repos", "profile_repos", "owner (admin)"),
            (
                ["--anonymous", *CONTRIBUTIONS],
                "/api/v1/people/alex/activity",
                "activity",
                "Issue #1",
            ),
        ):
            with self.subTest(args=args):
                data = EXAMPLES[key]
                cursor = data["items"][-1]["id"]
                page = dict(data, next=cursor)
                output = self.invoke([*args, "--before", "50"], page).stdout
                self.assertEqual(self.server.calls[0][:3], ("GET", path, {"before": ["50"]}))
                self.assertIn(expected, output)
                self.assertIn(f"gp {' '.join(args)} --before {cursor}", output)
                self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
                self.assertNotIn("--before", self.invoke(args, dict(items=[], next=None)).stdout)
        visitor = EXAMPLES["fork_social"]["source"]
        for args in (["starred"], ["profile", "repos", "lab"]):
            self.assertIn("visitor", self.invoke(args, dict(items=[visitor], next=None)).stdout)

    def test_profile_and_activity_do_not_require_inbox_state(self):
        self.assertIn(
            "I maintain the retry library.", self.invoke(PROFILE, EXAMPLES["profile"]).stdout
        )
        output = self.invoke(["profile", "show", "sam"], EXAMPLES["self_profile"]).stdout
        self.assertIn("Repositories: 0  Contributions: 0", output)
        for kind in ("issue", "issue_comment", "pull", "comment", "thread", "reply"):
            thread = 5 if kind in ("thread", "reply") else None
            row = dict(EXAMPLES["activity"]["items"][0], kind=kind, thread_id=thread)
            output = self.invoke(CONTRIBUTIONS, dict(items=[row], next=None)).stdout
            self.assertIn(f"{kind} by alex", output)
            self.assertIn("Issue #1" if kind.startswith("issue") else "PR #1", output)
            self.assertEqual("thread 5" in output, bool(thread))

    def test_lost_responses_and_exact_receipt_replay_for_all_writes(self):
        for args, path, fields, response, warning in (
            (RENAME, REPO + "/rename", dict(name="relay-core"), ACK, "reserved"),
            (FORK, REPO + "/forks", dict(name="retry-work"), EXAMPLES["fork_created"], "private"),
            (
                CANCEL,
                "/api/v1/account/forks/20/cancel",
                dict(name="previous-work"),
                EXAMPLES["cancelled_fork"],
                None,
            ),
            (STAR, REPO + "/star", dict(state="starred"), ACK, "members"),
            (["repo", "unstar", "8"], REPO + "/star", dict(state="unstarred"), ACK, None),
            (BIO, "/api/v1/account/profile", dict(bio=""), ACK, "public"),
            (
                [*BIO[:-1], "🪲" * 500],
                "/api/v1/account/profile",
                dict(bio="🪲" * 500),
                ACK,
                "public",
            ),
            (CREATE, REPO + "/projects", dict(name=CREATE[-1]), EXAMPLES["project_created"], None),
            (
                MOVE,
                REPO + "/projects/15/items",
                dict(kind="issue", number="1", column="active"),
                EXAMPLES["project_move_replay"],
                None,
            ),
            (
                [*MOVE[:4], "pull", "1", "none"],
                REPO + "/projects/15/items",
                dict(kind="pull", number="1", column="none"),
                ACK,
                None,
            ),
        ):
            with self.subTest(args=args):
                lost = self.invoke(args, status=None, exit_code=3, machine=True)
                notice, error = map(json.loads, lost.stderr.splitlines())
                key = notice["request_id"]
                self.assertEqual(uuid.UUID(key).version, 4)
                self.assertEqual(error["request_id"], key)
                self.assertIn("--request-id " + key, error["detail"])
                if warning:
                    self.assertIn(warning, notice["warning"])
                if args in (FORK, CANCEL):
                    self.assertIn("gp repo pending-forks", error["detail"])
                method, target, query, headers, body = self.server.calls[0]
                self.assertEqual((method, target, query), ("POST", path, {}))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(body, dict(fields, request_id=key))
                retry = self.invoke([*args, "--request-id", key], response, machine=True)
                self.assertEqual(json.loads(retry.stdout), response)
                self.assertEqual(self.server.calls[0][4], body)
                self.assertEqual(self.server.calls[0][1], path)

    def test_pending_forks_offer_retry_only_for_current_public_sources(self):
        page = EXAMPLES["pending_forks"]
        output = self.invoke(PENDING, page).stdout
        key = page["items"][0]["request_id"]
        retry = f"gp repo fork 8 retry-work --request-id {key}"
        self.assertIn(retry, output)
        self.assertEqual(output.count("gp repo fork "), 1)
        self.assertIn("gp repo cancel-fork 20 --confirm previous-work", output)
        self.invoke(CANCEL, ACK)
        self.assertNotEqual(self.server.calls[0][4]["request_id"], page["items"][1]["request_id"])
        result = self.invoke(
            shlex.split(retry)[1:],
            EXAMPLES["fork_created"],
            followups=[(200, PRIVATE), (200, BRANCHES), (200, EXAMPLES["fork_social"])],
            calls=4,
        )
        self.assertEqual(self.server.calls[0][4], dict(request_id=key, name="retry-work"))
        self.assertEqual(
            [call[1] for call in self.server.calls],
            [REPO + "/forks", REPOS + "/9", REPOS + "/9/branches", REPOS + "/9/social"],
        )
        self.assertIn("git clone " + PRIVATE["clone_url"], result.stdout)
        self.assertIn("git remote add upstream " + GUEST["clone_url"], result.stdout)
        hidden = self.invoke(
            FORK,
            EXAMPLES["fork_created"],
            followups=[(200, PRIVATE), (200, BRANCHES), (200, EXAMPLES["hidden_source"])],
            calls=4,
        )
        self.assertNotIn("upstream", hidden.stdout)
        wrong = dict(EXAMPLES["fork_social"], source=dict(EXAMPLES["fork_social"]["source"], id=7))
        mismatch = self.invoke(
            FORK,
            EXAMPLES["fork_created"],
            followups=[(200, PRIVATE), (200, BRANCHES), (200, wrong)],
            calls=4,
        )
        self.assertNotIn("upstream", mismatch.stdout)
        self.assertIn("Unexpected fork source", mismatch.stderr)
        unavailable = self.invoke(FORK, EXAMPLES["fork_created"], followups=[(404, {})], calls=2)
        self.assertIn("Repository ID: 9", unavailable.stdout)
        self.assertNotIn("Outcome unknown", unavailable.stderr)
        self.assertIn("gp repo show 9", unavailable.stderr)

    def test_fork_clone_selects_a_shell_quoted_branch_when_main_is_absent(self):
        branch = "topic/it's-$ready"
        refs = {"items": [{"name": branch, "oid": "d" * 40}]}
        result = self.invoke(
            FORK,
            EXAMPLES["fork_created"],
            followups=[(200, PRIVATE), (200, refs), (200, EXAMPLES["fork_social"])],
            calls=4,
        )
        clone = next(line for line in result.stdout.splitlines() if line.startswith("git clone"))
        self.assertEqual(
            shlex.split(clone), ["git", "clone", "--branch", branch, PRIVATE["clone_url"]]
        )

    def test_fork_clone_and_upstream_survive_an_oversized_branch_list(self):
        result = self.invoke(
            FORK,
            EXAMPLES["fork_created"],
            followups=[
                (200, PRIVATE),
                (413, EXAMPLES["fork_too_large"]),
                (200, EXAMPLES["fork_social"]),
            ],
            calls=4,
        )
        self.assertIn("git clone " + PRIVATE["clone_url"], result.stdout)
        self.assertIn("git remote add upstream " + GUEST["clone_url"], result.stdout)
        self.assertIn("git branch -r", result.stderr)

    def test_recovery_after_access_change_overflow_and_busy_lock(self):
        for args, status, error in (
            (FORK, 403, dict(code="forbidden", detail="Denied.")),
            (FORK, 404, dict(code="repository_not_found", detail="Unavailable.")),
            (FORK, 413, EXAMPLES["fork_too_large"]),
            (FORK, 503, EXAMPLES["fork_busy"]),
            (CANCEL, 403, dict(code="forbidden", detail="Denied.")),
            (CANCEL, 404, dict(code="not_found", detail="Unavailable.")),
            (CANCEL, 503, dict(code="service_unavailable", detail="Busy.")),
        ):
            result = self.invoke(args, error, status=status, exit_code=1)
            self.assertIn("gp repo pending-forks", result.stderr)
            self.assertNotIn("gp repo show 20", result.stderr)
            self.assertEqual("--request-id" in result.stderr, status == 503)
            if status == 413:
                self.assertIn("Cancel", result.stderr)
                self.assertNotIn("retry", result.stderr.splitlines()[-1].lower())
            result = self.invoke(args, error, status=status, exit_code=1, machine=True)
            reported = json.loads(result.stderr.splitlines()[-1])
            self.assertEqual(reported["code"], error["code"])
            self.assertIn("Account", reported["detail"])

    def test_rename_audit_and_project_replay(self):
        event = EXAMPLES["rename_audit"]
        for subject in (event["subject"], "a" * 64 + " -> " + "b" * 64):
            audit = dict(items=[dict(event, subject=subject)], next=None)
            self.assertIn(subject, self.invoke(["access", "audit", "8"], audit).stdout)
        self.invoke([*RENAME[:-1], "x" * 64], ACK)
        self.invoke([*RENAME[:-1], GUEST["name"]], ACK)
        self.assertEqual(self.server.calls[0][4]["name"], GUEST["name"])
        self.assertIn(
            "15  Client reliability",
            self.invoke(["project", "list", "8"], EXAMPLES["projects"]).stdout,
        )
        self.assertIn("Project ID: 15", self.invoke(CREATE, EXAMPLES["project_created"]).stdout)
        key = str(uuid.uuid4())
        for column, request_id in (("active", key), ("done", str(uuid.uuid4())), ("active", key)):
            self.invoke(
                [*MOVE[:-1], column, "--request-id", request_id], EXAMPLES["project_move_replay"]
            )
            self.assertEqual(self.server.calls[0][4]["column"], column)
        output = self.invoke(PROJECT, EXAMPLES["project_after_replay"]).stdout
        self.assertIn("active  PR #1  open", output)
        self.assertIn("done  Issue #1  open", output)
        for args, status, code in (
            (BIO, 400, "invalid_input"),
            (FORK, 409, "request_id_conflict"),
            (CANCEL, 400, "invalid_input"),
            (CREATE, 409, "project_exists"),
        ):
            error = (
                EXAMPLES["duplicate_project"]
                if args == CREATE
                else dict(code=code, detail="Rejected.")
            )
            result = self.invoke(args, error, status=status, machine=True, exit_code=1)
            self.assertEqual(json.loads(result.stderr.splitlines()[-1])["code"], code)

    def test_invalid_arguments_do_not_connect(self):
        for args in (
            *[["explore", "--query", q] for q in ("", " ", "é", "a\t", "x" * 130)],
            ["explore", "--kind", "other"],
            ["explore", "--query", "x", "--query", "y"],
            ["repo", "resolve", "lab/a/b"],
            ["repo", "resolve", "lab/a?b"],
            [*RENAME[:-1], "a" * 65],
            [*FORK[:-1], "../bad"],
            CANCEL[:-2],
            [*CANCEL, "--confirm", "again"],
            [*CANCEL[:-1], "owner/name"],
            [*PENDING, "--before", "0"],
            [*GAZERS, "--before", "01"],
            [*STAR, "--request-id", "bad"],
            [*PROFILE[:-1], "Alex"],
            BIO[:-2],
            [*BIO[:-1], "a" * 501],
            [*CREATE[:-1], "  "],
            [*CREATE[:-1], "a" * 81],
            [*MOVE[:4], "bug", "1", "done"],
            [*MOVE[:-2], "01", "done"],
            [*MOVE[:-1], "closed"],
            [*REGEX, "--definitions"],
            [*SYMBOL, "--definitions", "--definitions"],
            [*SYMBOL, "--ref", "main"],
            [*SYMBOL, "--repo", "8", "--before", "9"],
            [*SYMBOL, "--repo", "8", "--ref", " "],
            [*SYMBOL, "--repo", "-4"],
            ["code-search", "--query", "missing-mode"],
            *[[*SYMBOL[:-1], q] for q in ("$", "$ok", "x$", "é", "1name", "a\nb", "x" * 201)],
        ):
            with self.subTest(args=args):
                error = self.invoke(args, exit_code=2, machine=True)
                self.assertEqual(json.loads(error.stderr)["code"], "usage")

    def test_search_preserves_mixed_coverage_blank_lines_and_scan_cursor(self):
        response = self.invoke(REGEX, PAGE, machine=True)
        self.assertEqual(json.loads(response.stdout), PAGE)
        self.assertEqual(
            self.server.calls[0][:3], ("GET", "/api/v1/search/code", dict(q=["^$"], mode=["regex"]))
        )
        output = self.invoke(REGEX, PAGE).stdout
        positions = [output.index(f"lab/repo-{key} ") for key in (13, 11, 9, 12, 10)]
        self.assertEqual(sorted(positions), positions)
        for fragment in (
            "src/client.py:3: \n",
            "Empty repository",
            "unsupported",
            "unavailable",
            "main",
            PAGE["items"][0]["oid"],
            "--before 9",
        ):
            self.assertIn(fragment, output)
        self.assertEqual(output.count("0 matches"), 1)
        self.assertNotIn("--before 10", output)
        tail = self.invoke([*REGEX, "--before", "9"], EXAMPLES["regex_tail"])
        self.assertEqual(self.server.calls[0][2]["before"], ["9"])
        self.assertIn("too_large", tail.stdout)
        self.assertNotIn("--before", tail.stdout)
        self.assertNotIn("0 matches", tail.stdout)

    def test_search_query_is_data_and_api_errors_do_not_expose_hits(self):
        # '[' is invalid in Python. Git owns pattern validation even on an empty server.
        pattern = "["
        denied = dict(code="invalid_input", detail="Invalid expression.")
        for status, error in ((400, denied), (503, EXAMPLES["search_changed"])):
            result = self.invoke(
                [*REGEX[:-1], pattern], error, status=status, exit_code=1, machine=True
            )
            self.assertEqual(self.server.calls[0][2]["q"], [pattern])
            self.assertEqual(json.loads(result.stderr), dict(error, status=status))
        result = self.invoke([*REGEX[:-1], "[[:space:]]*"], PAGE)
        self.assertNotIn("[[:space:]]*", result.stdout)
        self.assertEqual(self.server.calls[0][2]["q"], ["[[:space:]]*"])
        self.assertIn("No repositories", self.invoke(SYMBOL, dict(items=[], next=None)).stdout)

    def test_scoped_literal_search_preserves_exact_query_and_ref(self):
        query, ref = "-hello+&? %é", "bugfix/a&b"
        args = ["code-search", "--query=" + query, "--mode", "literal", "--repo", "8", "--ref", ref]
        row = dict(
            PAGE["items"][0],
            repo=EXAMPLES["scoped_resolve"],
            ref=ref,
            items=[dict(path="a", line=2, text=query)],
        )
        data = dict(items=[row], next=None)
        self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
        self.assertEqual(
            self.server.calls[0][2], dict(q=[query], mode=["literal"], repo=["8"], ref=[ref])
        )
        self.invoke(args[:-2], data)
        self.assertNotIn("ref", self.server.calls[0][2])
        for bad in (
            dict(data, next=8),
            dict(items=[], next=None),
            dict(data, items=[dict(row, ref="main")]),
            dict(data, items=[dict(row, repo=PRIVATE)]),
            dict(data, items=[dict(row, items=[dict(path="a", line=1, text="wrong")])]),
        ):
            self.invoke(args, bad, exit_code=3)

    def test_filter_definition_hits_only_after_validation_in_both_formats(self):
        row, failed = SYMBOLS["items"]
        definition, reference = row["items"]
        self.assertEqual(json.loads(self.invoke(SYMBOL, SYMBOLS, machine=True).stdout), SYMBOLS)
        output = self.invoke(SYMBOL, SYMBOLS).stdout
        self.assertIn("likely definition  src/client.py:8:", output)
        self.assertIn("reference  src/client.py:27:", output)
        args = [*SYMBOL, "--definitions"]
        for hits, expected, label in (
            (row["items"], [definition], "likely definition  src/client.py:8:"),
            ([reference], [], "0 likely definitions"),
            ([], [], "0 matches"),
        ):
            data = dict(items=[dict(row, items=hits), failed], next=8)
            output = self.invoke(args, data).stdout
            self.assertIn(label, output)
            self.assertIn("too_large", output)
            self.assertIn("--before 8", output)
            self.assertNotIn("pause", output)
            actual = json.loads(self.invoke(args, data, machine=True).stdout)
            self.assertEqual(actual, dict(items=[dict(row, items=expected), failed], next=8))
            self.assertEqual(self.server.calls[0][2], dict(mode=["symbol"], q=["retry_delay"]))
        for bad in (
            dict(reference, definition=1),
            dict(reference, extra="leak"),
            dict(reference, text="unrelated"),
        ):
            self.invoke(
                args,
                dict(items=[dict(row, items=[definition, bad])], next=None),
                machine=True,
                exit_code=3,
            )

    def test_search_malformed_rows_and_page_bounds(self):
        row, empty, _, _, failed = PAGE["items"]
        hit = row["items"][0]
        for data in (
            dict(PAGE, next=10),
            dict(PAGE, next=True),
            dict(PAGE, next=7),
            dict(items=[], next=9),
            dict(items=[row, row], next=None),
            dict(items=[*PAGE["items"], *EXAMPLES["regex_tail"]["items"]], next=None),
            *[
                dict(items=[bad], next=None)
                for bad in (
                    dict(row, status="partial"),
                    dict(row, repo=PRIVATE),
                    dict(row, oid="bad"),
                    dict(row, ref=None),
                    dict(row, oid=None),
                    dict(empty, items=[hit]),
                    dict(failed, ref="main"),
                    dict(failed, oid=row["oid"]),
                    dict(row, items=[hit, hit]),
                    dict(row, items=[dict(hit, definition=True)]),
                    dict(row, items=[dict(hit, text="a\nb")]),
                    dict(row, items=[dict(hit, path="../file")]),
                    dict(row, items=[dict(hit, line=True)]),
                    dict(row, items=[dict(hit, line=n) for n in range(1, 202)]),
                    dict(row, items=[dict(hit, text="x" * (512 * 1024))]),
                    dict(row, items=[dict(hit, text="\x01" * 270000)]),
                )
            ],
        ):
            self.invoke(REGEX, data, machine=True, exit_code=3)
        self.invoke([*REGEX, "--before", "13"], PAGE, exit_code=3)
        self.invoke(REGEX, PAGE, missing=8 * 1024 * 1024, exit_code=3)
        rows = [
            dict(row, repo=source["repo"], items=[dict(hit, text="🦋" * 130000)])
            for source in PAGE["items"]
        ]
        large = dict(PAGE, items=rows)
        result = self.invoke(REGEX, large, machine=True)
        self.assertGreater(len(result.stdout), 7 * 1024 * 1024)
        self.assertEqual(json.loads(result.stdout), large)

    def test_invalid_discovery_data_never_prints_partial_results(self):
        social = EXAMPLES["fork_social"]
        pending, hidden = EXAMPLES["pending_forks"]["items"]
        card = EXAMPLES["project"]["items"][0]
        event = EXAMPLES["activity"]["items"][0]
        for args, data in (
            (RESOLVE, PRIVATE),
            (["--anonymous", *RESOLVE], EXAMPLES["scoped_resolve"]),
            (SOCIAL, social),
            (SOCIAL, dict(social, source=None, stars=True)),
            (SOCIAL, dict(EXAMPLES["scoped_social"], can_fork=True)),
            (["--anonymous", *SOCIAL], EXAMPLES["social"]),
            (["--anonymous", *SOCIAL], dict(EXAMPLES["guest_social"], source=PRIVATE)),
            (GAZERS, dict(items=[dict(id=1, user="Bad")], next=None)),
            (PENDING, dict(items=[dict(pending, source=PRIVATE)], next=None)),
            (PENDING, dict(items=[pending, dict(hidden, source_id=8)], next=None)),
            (PENDING, dict(items=[dict(hidden, request_id="bad")], next=None)),
            (
                PENDING,
                dict(items=[pending, dict(hidden, request_id=pending["request_id"])], next=None),
            ),
            (FORK, dict(id=8)),
            (CANCEL, dict(ok=1)),
            (STAR, dict(ok=True, extra="secret")),
            (PROFILE, dict(EXAMPLES["profile"], repositories=True)),
            (PROFILE, dict(EXAMPLES["profile"], user="other")),
            (PROFILE, dict(EXAMPLES["profile"], bio="x" * 501)),
            (PROFILE_REPOS, dict(items=[social["source"]], next=None)),
            (CONTRIBUTIONS, dict(items=[dict(event, actor="other")], next=None)),
            (["activity"], dict(items=[dict(event, state="inbox")], next=None)),
            (["activity"], dict(items=[dict(event, thread_id=None)], next=None)),
            (CREATE, dict(id=False)),
            (PROJECT, dict(EXAMPLES["project"], id=16)),
            (PROJECT, dict(EXAMPLES["project"], items=[card, dict(card, column="done")])),
            (PROJECT, dict(EXAMPLES["project"], items=[dict(card, column="none")])),
            (PROJECT, dict(EXAMPLES["project"], items=[dict(card, kind="pull", state="resolved")])),
            (
                PROJECT,
                dict(EXAMPLES["project"], items=list(reversed(EXAMPLES["project"]["items"]))),
            ),
            (
                ["project", "list", "8"],
                dict(items=[dict(id=n, name=str(n)) for n in range(1, 102)]),
            ),
        ):
            with self.subTest(args=args):
                result = self.invoke(args, data, machine=True, exit_code=3)
                self.assertEqual(
                    json.loads(result.stderr.splitlines()[-1])["code"], "invalid_response"
                )

    def test_control_characters_are_escaped_in_human_output(self):
        unsafe = "value\x1b]52;fake\x07\r\u202e"
        card = EXAMPLES["project"]["items"][0]
        event = EXAMPLES["activity"]["items"][0]
        row = PAGE["items"][0]
        for args, data in (
            (PROFILE, dict(EXAMPLES["profile"], bio=unsafe)),
            (PROJECT, dict(EXAMPLES["project"], name=unsafe, items=[dict(card, title=unsafe)])),
            (["activity"], dict(items=[dict(event, title=unsafe)], next=None)),
            (
                REGEX,
                dict(
                    items=[dict(row, ref=unsafe, items=[dict(path=unsafe, line=1, text=unsafe)])],
                    next=None,
                ),
            ),
        ):
            output = self.invoke(args, data).stdout
            self.assertIn("value\\x1b", output)
            for char in ("\x1b", "\x07", "\r", "\u202e"):
                self.assertNotIn(char, output)
            self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
