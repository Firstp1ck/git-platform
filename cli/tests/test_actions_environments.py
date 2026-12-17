import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

ROOT = REPOS + "/7/actions/environments"
LIST = ["actions", "environment", "list", "7"]
SHOW = ["actions", "environment", "show", "7", "pRod"]
SET = ["actions", "environment", "set", "7", "pRod", "--confirm", "--version"]
DELETE = ["actions", "environment", "delete", "7", "pRod", "--version", "8", "--confirm"]
RULES = ["--wait-timer", "0", "--branch-policy", "all", "--no-reviewers"]
ROW = dict(
    name="Prod",
    version=8,
    reviewers=["alex", "lab"],
    wait_timer=17,
    branch_policy="selected",
    patterns=["branch:main", "tag:v*"],
    receiver="builds",
    updated_by="lab",
    updated_at="2026-12-17T08:00:00Z",
)


class ActionsEnvironments(LoopbackCase):
    def test_member_reads_stored_names_and_escaped_rules(self):
        row = dict(ROW, reviewers=["", "", "lab"], patterns=["tag:v\u202e*"], receiver=None)
        for args, path, reply in (
            (LIST, ROOT, {"items": [row, dict(ROW, name="QA")]}),
            (SHOW, ROOT + "/pRod", row),
        ):
            result = self.invoke(args, reply, machine=True)
            self.assertEqual(json.loads(result.stdout), reply)
            method, target, query, headers, body = self.server.calls[0]
            self.assertEqual((method, target, query, body), ("GET", path, {}, None))
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            text = self.invoke(args, reply).stdout
            self.assertNotIn("\u202e", text)
            self.assertEqual(text.count("missing reviewer"), 2)
            for part in (
                "Prod",
                "version 8",
                "17",
                "selected",
                r"tag:v\u202e*",
                "lab",
                ROW["updated_at"],
            ):
                self.assertIn(part, text)
        self.assertIn("No environments", self.invoke(LIST, {"items": []}).stdout)

    def test_one_post_per_attempt_with_original_spelling_and_order(self):
        selected = [
            *SET,
            "8",
            "--branch-policy",
            "selected",
            "--wait-timer",
            "43200",
            "--reviewer",
            "lab",
            "--reviewer",
            "alex",
            "--pattern",
            "tag:v*",
            "--pattern",
            "branch:release/**",
        ]
        body = dict(
            version="8",
            reviewers="lab,alex",
            wait_timer="43200",
            branch_policy="selected",
            patterns="tag:v*\nbranch:release/**",
        )
        saved = {"name": "Prod", "version": 12}
        for args, suffix, fields, receipt, warning in (
            (selected, "", body, saved, "Replace all rules"),
            (
                selected + ["--receiver", "builds"],
                "",
                dict(body, receiver="builds"),
                saved,
                "current revision",
            ),
            (
                selected + ["--clear-receiver"],
                "",
                dict(body, receiver=""),
                saved,
                "Remove the receiver",
            ),
            (
                DELETE,
                "/delete",
                {"version": "8"},
                {"name": "Prod", "deleted": True},
                "variables and secrets",
            ),
        ):
            lost = self.invoke(args, status=None, machine=True, exit_code=3)
            notice, error = map(json.loads, lost.stderr.splitlines())
            request_id = notice["request_id"]
            self.assertEqual(uuid.UUID(request_id).version, 4)
            for part in (warning, "waiting for approval", "pRod", "version 8"):
                self.assertIn(part, notice["warning"])
            for part in ("--request-id " + request_id, "case", "order", "receiver"):
                self.assertIn(part, error["detail"])
            method, path, query, headers, sent = self.server.calls[0]
            self.assertEqual((method, path, query), ("POST", ROOT + "/pRod" + suffix, {}))
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(sent, dict(fields, request_id=request_id))
            replay = self.invoke([*args, "--request-id", request_id], receipt)
            self.assertEqual(self.server.calls[0][-1], sent)
            self.assertIn("Receipt for Prod", replay.stdout)
            self.assertIn("earlier change", replay.stdout)

    def test_bounds_and_explicit_removal_of_protection(self):
        args = [*SET, "0", *RULES]
        reply = {"name": "pRod", "version": 10}
        result = self.invoke(args, reply, machine=True)
        self.assertEqual(json.loads(result.stdout), reply)
        self.assertEqual(self.server.calls[0][-1]["reviewers"], "")
        self.assertEqual(self.server.calls[0][-1]["patterns"], "")
        patterns = [f"branch:{i:0255}" for i in range(50)]
        selected = [*SET, str(10**18), "--branch-policy", "selected", "--wait-timer", "1"]
        for user in ("a" * 64, "b", "c", "d", "e", "f"):
            selected.extend(["--reviewer", user])
        for pattern in patterns:
            selected.extend(["--pattern", pattern])
        self.invoke(selected, dict(reply, version=10**18 + 2))
        self.assertEqual(self.server.calls[0][-1]["patterns"], "\n".join(patterns))
        self.invoke([*selected, "--reviewer", "g"], exit_code=2)
        self.invoke([*selected, "--pattern", "tag:x"], exit_code=2)

    def test_invalid_options_do_not_reach_server(self):
        save = [*SET, "0", *RULES]
        selected = [*SET, "0", *RULES[:3], "selected", "--no-reviewers"]
        for args in (
            ["--anonymous", *LIST],
            DELETE[:-1],
            [*DELETE[:-2], "0", "--confirm"],
            [*SET[:5], "--version", "0", *RULES],
            save[:-1],
            [*SET, "0", *RULES[2:]],
            [*SET, "0", *RULES[:2], "--no-reviewers"],
            [*save, "--confirm"],
            [*save, "--request-id", "bad"],
            [*save, "--version", "1"],
            [*save, "--reviewer", "lab"],
            [*save, "--pattern", "branch:main"],
            [*save, "--receiver", "builds", "--clear-receiver"],
            [*save, "--receiver", "a", "--receiver", "b"],
            [*save[:-1], "--reviewer", "lab", "--reviewer", "lab"],
            selected,
            [*selected, "--pattern", "tag:x", "--pattern", "tag:x"],
        ):
            self.invoke(args, exit_code=2)
        for head, values, tail in (
            (SHOW[:-1], ("...", "a/b", "ü", "a" * 256), []),
            (SET, ("01", "-1", "1" * 20), RULES),
            (save[:9], ("01", "43201", "-1"), RULES[2:]),
            ([*save[:-1], "--reviewer"], ("", "a,b", "A", "a" * 65), []),
            ([*save, "--receiver"], ("", "bad/name", "A", "a" * 33), []),
            (
                [*selected, "--pattern"],
                (
                    "tag:",
                    "ref:a",
                    "tag:a\nbranch:b",
                    "tag:\x7f",
                    "tag:[x]",
                    "tag:a\\b",
                    "tag:" + "a" * 256,
                ),
                [],
            ),
        ):
            for value in values:
                self.invoke([*head, value, *tail], exit_code=2)
        for prefix in ("run_", "spc_", "pkg_"):
            self.invoke(save, GIT_PLATFORM_TOKEN=prefix + "x" * 43, exit_code=2)

    def test_reject_whole_document_before_output(self):
        for change in (
            dict(name="..."),
            dict(version=True),
            dict(version=2**63),
            dict(wait_timer=True),
            dict(wait_timer=43201),
            dict(receiver=""),
            dict(receiver="bad/name"),
            dict(reviewers=["lab", "alex"]),
            dict(reviewers=["lab", "lab"]),
            dict(reviewers=["invalid,slug"]),
            dict(reviewers=[""] * 7),
            dict(branch_policy="protected"),
            dict(patterns=[]),
            dict(patterns=["tag:v", "branch:a"]),
            dict(patterns=["tag:v", "tag:v"]),
            dict(patterns=["tag:\ud800"]),
            dict(patterns=["branch:\n"]),
            dict(patterns=["tag:x"] * 51),
            dict(updated_by="Lab"),
            dict(updated_at="today"),
            dict(secret="unexpected"),
        ):
            self.invoke(LIST, {"items": [dict(ROW, name="A"), dict(ROW, **change)]}, exit_code=3)
        for rows in (
            [ROW, dict(ROW, name="prod")],
            [ROW, dict(ROW, name="A")],
            [dict(ROW, name=f"x{i:03}") for i in range(101)],
        ):
            self.invoke(LIST, {"items": rows}, machine=True, exit_code=3)
        self.invoke(SHOW, dict(ROW, name="Other"), exit_code=3)
        self.invoke(SHOW, ROW, missing=1, exit_code=3)

    def test_uncertain_receipts_and_safe_refusals(self):
        save = [*SET, "8", *RULES]
        for args, reply in (
            (save, {"name": "Prod", "version": 8}),
            (save, {"name": "Other", "version": 10}),
            (save, {"name": "Prod", "version": 10, "extra": True}),
            (DELETE, {"name": "Prod", "deleted": 1}),
            (DELETE, {"name": "Other", "deleted": True}),
        ):
            self.assertIn("Outcome unknown", self.invoke(args, reply, exit_code=3).stderr)
        for status, code, hint in (
            (403, "forbidden", "administrators"),
            (409, "actions_environment_conflict", "environment show"),
            (409, "request_id_conflict", "Outcome unknown"),
            (500, "unexpected", "Outcome unknown"),
        ):
            reply = {"code": code, "detail": "unexpected"}
            result = self.invoke(save, reply, status=status, exit_code=1)
            self.assertIn(hint, result.stderr)
            self.assertNotIn("unexpected", result.stderr)
        self.invoke(save, status=307, exit_code=1)

    def test_account_refusal_before_replay_leaves_original_outcome_unknown(self):
        identity = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        self.invoke(
            ["account", "add", "WORK", "--user", identity["user"], "--origin", self.origin],
            identity,
            **env,
        )
        request_id = str(uuid.uuid4())
        result = self.invoke(
            ["--account", "WORK", *DELETE, "--request-id", request_id],
            dict(identity, user="other"),
            exit_code=2,
            calls=1,
            **env,
        )
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.assertIn("Outcome unknown", result.stderr)
        self.assertIn("--request-id " + request_id, result.stderr)
