"""Exercise gp's shared examples against both Actions variable routes."""

from datetime import datetime
from unittest.mock import patch

from hosting.actions import environments, variables

from .test_actions_cli_contract import EXAMPLES
from .test_landing import LandingCase
from .test_reviews import key


class VariableExamples(LandingCase):
    def test_scopes_versions_and_replay_after_recreation(self):
        root = self.url + "/actions"
        env = root + "/environments/Production"
        rules = dict(reviewers="", wait_timer="0", branch_policy="all", patterns="")
        self.assertEqual(self.write(env, version="0", **rules)["version"], 1)
        repo = root + "/variables/tArget"
        scoped = root + "/environments/proDUCTION/variables/tArget"
        scopes = [(repo, "variable"), (scoped, "environment_variable")]
        with (
            patch.object(variables, "timezone") as clock,
            patch.object(environments, "timezone", clock),
        ):
            clock.now.return_value = datetime.fromisoformat("2026-12-17T08:00:00Z")
            for path, prefix in scopes:
                body = EXAMPLES[prefix + "_set_request"]
                self.error(self.post(self.member, path, **body), 403, "forbidden")
                self.assertEqual(self.write(path, **body), EXAMPLES[prefix + "_set"])
                other_case = path.replace("tArget", "TARGET")
                self.error(self.post(self.owner, other_case, **body), 409, "request_id_conflict")
                changed = dict(body, value="different")
                self.error(self.post(self.owner, path, **changed), 409, "request_id_conflict")

        for path, prefix in scopes:
            listing = self.member.get(path.rsplit("/", 1)[0])
            self.assertEqual(listing.json(), EXAMPLES[prefix + "_list"])
            self.assertEqual(self.member.get(path).json(), EXAMPLES[prefix + "_show"])

        self.assertEqual(self.write(repo, value="west", version="2")["version"], 4)
        for path, prefix in reversed(scopes):
            body = EXAMPLES[prefix + "_delete_request"]
            self.assertEqual(self.write(path + "/delete", **body), EXAMPLES[prefix + "_deleted"])
            self.error(self.member.get(path), 404, "not_found")

        self.assertEqual(self.write(env, version="5", **dict(rules, wait_timer="1"))["version"], 7)
        stale = self.post(self.owner, scoped, value="east", version="5", request_id=key())
        self.error(stale, 409, "actions_environment_conflict")
        for path, prefix in scopes:
            version = "0" if path == repo else "7"
            self.write(path, value="replacement", version=version)
            for suffix, operation, receipt in (
                ("", "set", "set"),
                ("/delete", "delete", "deleted"),
            ):
                body = EXAMPLES[f"{prefix}_{operation}_request"]
                self.assertEqual(self.write(path + suffix, **body), EXAMPLES[f"{prefix}_{receipt}"])
            self.assertEqual(self.member.get(path).json()["value"], "replacement")
