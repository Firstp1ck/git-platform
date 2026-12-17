import copy
import json
import tempfile
from unittest.mock import patch

from test_gp import FIXTURES, REPOS, TOKEN, Handler, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
DETAIL = EXAMPLES["deployment_cli_detail"]
PAGE = EXAMPLES["deployment_cli_page"]
ROW = PAGE["items"][0]
ROOT = REPOS + "/7/actions/deployments"
LIST = ["actions", "deployment", "list", "7"]
SHOW = ["actions", "deployment", "show", "7", "42"]


class ActionsDeployments(LoopbackCase):
    def check_get(self, path, params):
        method, target, query, headers, body = self.server.calls[-1]
        self.assertEqual((method, target, query, body), ("GET", path, params, None))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_member_reads_one_page_or_one_deployment(self):
        for args, path, reply in ((LIST, ROOT, PAGE), (SHOW, ROOT + "/42", DETAIL)):
            result = self.invoke(args, reply, machine=True)
            self.assertEqual(json.loads(result.stdout), reply)
            self.check_get(path, {})
        output = self.invoke(SHOW, DETAIL).stdout
        for part in (
            "Deployment 42  failure",
            "Production version 3",
            "Run 51 attempt 2",
            "Job deploy",
            "Job row 93",
            "Matrix region=west",
            "Actor alex",
            "Reviewer lab",
            ROW["sha"],
            ROW["digest"],
            "Job report: pending",
            "Job outcome (server): success",
            "Receiver: failure",
            "Attempt 1: timeout",
            "Ledger checks 1",
            "Latest rejected",
        ):
            self.assertIn(part, output)
        self.assertIn("No deployments", self.invoke(LIST, {"items": [], "next": None}).stdout)

    def test_named_account_cursor_filter_and_disconnected_read(self):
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
        args = ["--account", "WORK", *LIST, "--environment", "PRODuction", "--before", "100"]
        self.invoke(args, dict(identity, user="other"), calls=1, exit_code=2, **env)
        self.check_get("/api/v1/account/identity", {})
        page = {"items": [dict(ROW, id=i) for i in range(99, 49, -1)], "next": 50}
        result = self.invoke(args, page, preview=identity, calls=2, **env)
        self.check_get(ROOT, {"environment": ["PRODuction"], "before": ["100"]})
        self.assertIn(
            "gp --account WORK actions deployment list 7 --environment=PRODuction --before 50",
            result.stdout,
        )

        class KeepAlive(Handler):
            protocol_version = "HTTP/1.1"

        def disconnect(handler, status):
            handler.close_connection = True

        with patch.object(self.server, "RequestHandlerClass", KeepAlive):
            self.invoke(
                ["--account", "WORK", *SHOW],
                identity,
                followups=[(None, disconnect)],
                calls=2,
                exit_code=3,
                **env,
            )
            self.check_get(ROOT + "/42", {})

    def test_equal_timestamps_controls_and_long_history(self):
        row = copy.deepcopy(DETAIL)
        row["matrix_key"] = "x" * 10000
        row["comment"] = "a\n\x1b[2J"
        item = row["statuses"][3]
        item.update(description="a\0\u202eb", log_url="https://example.test/\u202e")
        row["statuses"][3:4] = [dict(item) for _ in range(150)]
        result = self.invoke(SHOW, row, machine=True)
        self.assertEqual(json.loads(result.stdout), row)
        output = self.invoke(SHOW, row).stdout
        for part in (r"a\x00\u202eb", r"a\n\x1b[2J", r"test/\u202e", "earlier statuses", "--json"):
            self.assertIn(part, output)
        for char in ("\x00", "\x1b", "\u202e"):
            self.assertNotIn(char, output)
        self.assertLess(len(output), 10000)
        row["statuses"][1]["source"] = "unknown"
        self.invoke(SHOW, row, exit_code=3)

    def test_late_job_report_does_not_change_job_or_receiver_outcome(self):
        row = copy.deepcopy(DETAIL)
        row["state"] = "queued"
        row["statuses"].append(
            dict(row["statuses"][3], state="queued", created_at="2026-12-17T08:00:08Z")
        )
        output = self.invoke(SHOW, row).stdout
        self.assertIn("Deployment 42  queued", output)
        self.assertIn("Job report: queued", output)
        self.assertIn("Job outcome (server): success", output)
        self.assertIn("Receiver state rejected", output)

    def test_resolution_requires_an_exhausted_request_and_nonblank_comment(self):
        row = copy.deepcopy(DETAIL)
        request = row["request"]
        request["attempt_count"] = 4
        at = request["resolved_at"]
        request["attempts"] = [
            dict(
                request["attempts"][0],
                number=i,
                started_at=at,
                finished_at=at,
                check_outcome="absent",
                check_status=404,
            )
            for i in range(1, 5)
        ]
        resolution = dict(state="rejected", actor="lab", comment="no\n\u202e", created_at=at)
        request["resolution"] = resolution
        self.assertIn(r"Administrator resolution: rejected by lab", self.invoke(SHOW, row).stdout)
        for change in ({"comment": "\u0085"}, {"state": "accepted"}, {"actor": None}):
            request["resolution"] = dict(resolution, **change)
            self.invoke(SHOW, row, exit_code=3)

    def test_stopped_request_and_direct_receiver_outcomes(self):
        for state, final, code in (
            ("accepted", "success", 202),
            ("rejected", "failure", 403),
            ("stopped", "error", None),
        ):
            row = copy.deepcopy(DETAIL)
            row.update(state=final, receiver_state=state)
            request = row["request"]
            request.update(state=state)
            row["statuses"][-1].update(state=final)
            if code is None:
                request.update(reason="environment_changed", attempts=[], attempt_count=0)
            else:
                request["attempts"][0].update(
                    outcome=state,
                    http_status=code,
                    finished_at=request["resolved_at"],
                    checks=0,
                    checked_at=None,
                    check_status=None,
                    check_outcome=None,
                )
            self.assertEqual(json.loads(self.invoke(SHOW, row, machine=True).stdout), row)

    def test_reject_inconsistent_pages_and_wrong_identity_before_output(self):
        for rows, cursor in (
            ([ROW, ROW], None),
            ([ROW, dict(ROW, id=43)], None),
            ([ROW], 40),
            ([ROW, dict(ROW, id=41, environment="qa")], None),
            ([], 42),
            ([dict(ROW, id=50)], None),
            ([dict(ROW, job_id=True)], None),
        ):
            self.invoke(
                [*LIST, "--environment", "production", "--before", "50"],
                {"items": rows, "next": cursor},
                exit_code=3,
            )
        for changes in (
            {"id": 93},
            {"id": True},
            {"reviewer": None},
            {"state": "success"},
            {"receiver_state": "accepted"},
            {"request": None},
            {"statuses": []},
            {"url": ""},
            {"digest": ROW["sha"]},
            {"extra": None},
        ):
            with self.subTest(changes=changes):
                self.invoke(SHOW, dict(DETAIL, **changes), machine=True, exit_code=3)

    def test_reject_bad_history_attempts_checks_and_resolutions(self):
        for path, changes in (
            (("statuses", 1), {"created_at": ROW["created_at"].replace("00Z", "30Z")}),
            (("statuses", 2), {"state": "success"}),
            (("statuses", 3), {"state": "waiting"}),
            (("statuses", 4), {"source": "job", "environment_url": ""}),
            (("statuses", 5), {"created_at": "2026-12-17T08:00:05Z"}),
            (("statuses", 6), {"source": "server"}),
            (("request",), {"attempt_count": 2}),
            (("request",), {"resolvable": True}),
            (
                ("request",),
                {
                    "resolution": dict(
                        state="rejected",
                        actor="lab",
                        comment="no",
                        created_at=DETAIL["request"]["resolved_at"],
                    )
                },
            ),
            (("request", "attempts", 0), {"checks": False}),
            (("request", "attempts", 0), {"finished_at": None}),
            (("request", "attempts", 0), {"number": 2}),
            (("request", "attempts", 0), {"http_status": 408}),
            (("request", "attempts", 0), {"check_status": 404}),
            (("request", "attempts", 0), {"check_outcome": "accepted"}),
        ):
            with self.subTest(path=path, changes=changes):
                row = copy.deepcopy(DETAIL)
                target = row
                for key in path:
                    target = target[key]
                target.update(changes)
                self.invoke(SHOW, row, exit_code=3)

    def test_no_writes_or_fallback_on_refusal_or_old_server(self):
        for status, reply, hint in (
            (403, {"code": "forbidden", "detail": "Denied."}, "membership"),
            (404, b"missing", "Older servers"),
        ):
            self.assertIn(hint, self.invoke(SHOW, reply, status=status, exit_code=1).stderr)
        self.invoke(SHOW, status=307, exit_code=1)
        for args in (
            ["--anonymous", *LIST],
            [*SHOW[:-1], "01"],
            [*SHOW, "--before", "1"],
            [*LIST, "--before", "0"],
            [*LIST, "--environment", ""],
            [*LIST, "--environment", "../"],
            [*LIST, "--environment", "prod", "--environment", "qa"],
        ):
            self.invoke(args, exit_code=2)
        for prefix in ("run_", "pkg_"):
            self.invoke(SHOW, GIT_PLATFORM_TOKEN=prefix + "x" * 43, exit_code=2)
