"""`gp actions workflow require` against the real branch rule and required_jobs endpoint.

The CLI module builds each request body, the server applies it to a protected rule whose
workflow policies were approved through the Node validator, and the CLI's own validator then
has to accept the saved receipt. The shared examples must match once the live rule version and
request ID are substituted. No supervisor polls, so nothing runs.
"""

import json
from argparse import Namespace

from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_actions_m8_requirements import RequiredJobsCase
from .test_reviews import key

CI = ".github/workflows/ci.yml"
# A second policy whose tuple order differs from the order of its "path:job" line.
CI_YML = ".github/workflows/ci.yml.yml"
QUEUE_WORKFLOW = """name: CI
on:
  pull_request:
  merge_group:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo test
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
"""
REPLACE = [f"{CI}:test", f"{CI}:lint"]
QUEUE = [f"{CI_YML}:test", f"{CI}:test", f"{CI}:call/build"]


class RequireCliTests(RequiredJobsCase):
    def setUp(self):
        super().setUp()
        self.cli = cli_validator()
        commit = self.commit_files({CI: QUEUE_WORKFLOW, CI_YML: QUEUE_WORKFLOW}, "queue ci")
        self.approve(CI, commit, version=1)
        self.approve(CI_YML, commit, version=0)

    def args(self, jobs=None, queue=None, *, clear=False, version=None, branch="main"):
        return Namespace(
            action="actions_require",
            id=self.repo_row.pk,
            branch=branch,
            version=str(self.version if version is None else version),
            jobs=jobs,
            queue=queue,
            clear=clear,
            account=None,
            anonymous=False,
        )

    def send(self, args, request_id=None, client=None):
        """POST exactly the body the CLI builds; returns (payload, response)."""
        path, payload = self.cli.endpoint(args)
        self.assertEqual(path, self.required_url)
        payload["request_id"] = request_id or key()
        response = (client or self.owner).post(
            path, json.dumps(payload), content_type="application/json"
        )
        return payload, response

    def applied(self, args, request_id=None):
        payload, response = self.send(args, request_id)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(self.cli.validate(args, data), data)
        self.version = data["version"]
        return payload, data

    def current(self, branch="main"):
        response = self.owner.get(self.required_url, {"branch": branch})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def set_rule(self, queue_only):
        self.write(
            self.policy_url,
            branch="main",
            version=str(self.version),
            protected="true",
            approvals="0",
            checks="",
            queue_only=queue_only,
        )
        self.version = self.current()["version"]

    def refused(self, response, status, example):
        self.assertEqual((response.status_code, response.json()), (status, EXAMPLES[example]))

    def example(self, name, version, request_id):
        return dict(EXAMPLES[name], version=version, request_id=request_id)

    def test_replacement_queue_checks_and_clear_match_the_examples(self):
        start = self.version
        args = self.args(REPLACE, "false")
        payload, data = self.applied(args)
        self.assertEqual(
            payload, self.example("require_request", str(start), payload["request_id"])
        )
        self.assertEqual(data, dict(EXAMPLES["required"], version=start + 1))
        self.assertEqual(self.current(), data)
        self.assertIn(
            "Replaced the required Actions jobs for branch main", self.cli.human(args, data)
        )

        self.set_rule("true")
        args = self.args(QUEUE, "true")
        before = self.version
        payload, data = self.applied(args)
        self.assertEqual(
            payload, self.example("require_queue_request", str(before), payload["request_id"])
        )
        self.assertEqual(data, dict(EXAMPLES["required_queue"], version=before + 1))
        self.assertEqual(self.current(), data)

        # The same list without queue checks is a change; repeating it is not.
        args = self.args(QUEUE, "false")
        _, off = self.applied(args)
        self.assertEqual(off, dict(data, version=before + 2, queue=False))
        again = self.args(QUEUE, "false")
        _, same = self.applied(again)
        self.assertEqual(same, off)
        self.assertIn(
            "No change: branch main already had this selection", self.cli.human(again, same)
        )

        args = self.args(clear=True)
        before = self.version
        payload, data = self.applied(args)
        self.assertEqual(
            payload, self.example("require_clear_request", str(before), payload["request_id"])
        )
        self.assertEqual(data, dict(EXAMPLES["required_cleared"], version=before + 1))
        self.assertEqual(self.current(), data)
        self.assertIn("Cleared the required Actions jobs", self.cli.human(args, data))
        _, same = self.applied(self.args(clear=True))
        self.assertEqual(same, data)

    def test_stale_denied_invalid_and_unauthenticated_requests_change_nothing(self):
        _, saved = self.applied(self.args(REPLACE, "false"))

        stale = self.args(QUEUE, "false", version=saved["version"] - 1)
        self.refused(self.send(stale)[1], 409, "rule_changed")
        hint = self.cli.problem_hint(stale, 409, "policy_changed")
        self.assertIn("gp actions workflow requirements", hint)
        self.assertIn("--branch=main", hint)

        self.refused(self.send(self.args(QUEUE, "false"), client=self.member)[1], 403, "forbidden")

        anonymous = self.client.post(
            self.required_url,
            json.dumps(self.cli.endpoint(self.args(clear=True))[1] | {"request_id": key()}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer not-a-real-token",
        )
        self.assertEqual(anonymous.status_code, 401)

        # Queue checks need a rule that merges only through the queue.
        response = self.send(self.args(REPLACE, "true"))[1]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_input")
        self.assertIn("merges only through the queue", response.json()["detail"])

        unprotected = self.args(REPLACE, "false", version=0, branch="fix/http")
        self.refused(self.send(unprotected)[1], 400, "required_unprotected")
        self.assertIn("protected branch", self.cli.problem_hint(unprotected, 400, "invalid_input"))
        self.assertEqual(self.current(), saved)

    def test_an_explicit_retry_replays_the_recorded_rule_after_a_later_change(self):
        start = self.version
        first = self.args(REPLACE, "false")
        request_id = key()
        payload, lost = self.send(first, request_id)
        self.assertEqual(lost.status_code, 200, lost.content)
        recorded = lost.json()
        self.version = recorded["version"]
        _, later = self.applied(self.args(QUEUE, "false"))
        self.assertEqual(later["version"], start + 2)

        # The identical retry gets the stored receipt, not the current rule.
        _, replay = self.send(first, request_id)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json(), recorded)
        self.assertTrue(self.cli.validate(first, replay.json()))
        self.assertIn("a replay can describe an older rule", self.cli.human(first, replay.json()))
        self.assertEqual(self.current(), later)
        # Negative control: the current rule is not a receipt for the first request.
        self.assertFalse(self.cli.validate(first, later))

        # The same request ID with another selection is refused and changes nothing.
        changed = self.args(REPLACE, "false", version=start)
        changed.jobs = [f"{CI}:lint"]
        self.refused(self.send(changed, request_id)[1], 409, "request_id_conflict")
        self.assertEqual(self.current(), later)

    def test_tampered_receipts_fail_the_cli_check(self):
        args = self.args(QUEUE, "false")
        version = self.version
        _, data = self.applied(args)
        lint = {"path": CI, "job": "lint"}
        for reply in (
            dict(data, version=version + 2),
            dict(data, version=version - 1),
            dict(data, version=str(version + 1)),
            dict(data, queue=True),
            dict(data, branch="fix/http"),
            dict(data, jobs=list(reversed(data["jobs"]))),
            dict(data, jobs=data["jobs"][:-1]),
            dict(data, jobs=[*data["jobs"], lint]),
            {"ok": True},
        ):
            with self.subTest(reply=reply):
                self.assertFalse(self.cli.validate(args, reply))
        self.assertTrue(self.cli.validate(args, data))
