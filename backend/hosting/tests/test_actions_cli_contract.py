"""The shared Actions policy examples match what the server's GET endpoints return.

Fixture tests compare the examples with serialized rows. A separate approval test exercises
the Node validator and Git tree metadata that the fixture rows alone cannot establish.
"""

import copy
import json
import sys
from argparse import Namespace
from pathlib import Path

from django.contrib.auth.models import User

from hosting.models import ActionDefinition, ActionPin, ActionPolicy

from . import test_actions_m1 as m1
from .test_landing import LandingCase

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = json.loads((ROOT / "wiki/fixtures/actions.json").read_text())
DEFINITION_FIELDS = (
    "source_commit",
    "root_sha256",
    "graph_sha256",
    "files",
    "limits",
    "engine_revision",
)


def cli_validator():
    sys.path.insert(0, str(ROOT / "cli"))
    try:
        import gp_actions
    finally:
        sys.path.remove(str(ROOT / "cli"))
    return gp_actions


def shape(value):
    """Key sets and JSON types, so live text and identifiers can change without breaking it."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(item) for item in value]
    return type(value).__name__


class ApprovedPolicyCliTests(m1.ActionsM1Case):
    def test_read_approved_policy_and_disabled_revision(self):
        path = ".github/workflows/ci.yml"
        commit = self.commit_files(
            {path: m1.VALID_WORKFLOW, ".github/actions/greet/action.yml": m1.LOCAL_ACTION_V1}
        )
        approved = self.approve_req(path, ref=commit)
        self.assertEqual(approved.status_code, 200, approved.content)
        policy = approved.json()["id"]
        url = f"{self.actions_url}/{policy}"
        disabled = self.write(f"{url}/disable")
        cli = cli_validator()
        for action, route in (
            ("actions_show", url),
            ("actions_list", self.actions_url),
            ("actions_history", f"{url}/history"),
        ):
            with self.subTest(action=action):
                args = Namespace(action=action, id=self.repo_row.pk, policy=policy, before=None)
                response = self.member.get(route)
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(cli.validate(args, data), data)
                output = cli.human(args, data)
                self.assertIn(commit, output)
                if action == "actions_show":
                    self.assertEqual(data, approved.json())
                    files = {row["file"]: row for row in data["files"]}
                    self.assertRegex(
                        files[".github/actions/greet/action.yml"]["tree_oid"], r"^[a-f0-9]{40}$"
                    )
                    self.assertIn("actions/upload-artifact@v4", output)
                    self.assertIn(".github/actions/greet/action.yml", output)
                else:
                    expected = [disabled["id"]]
                    if action == "actions_history":
                        expected.append(policy)
                    self.assertEqual([row["id"] for row in data["items"]], expected)
                    self.assertIn("disabled", output)


class ActionsCliContractTests(LandingCase):
    def setUp(self):
        super().setUp()
        self.gp_actions = cli_validator()
        self.actions_url = self.url + "/actions"
        self.ids = {}

    def seed(self):
        """Store the history example's revisions; the tables are append-only, so tests opt in."""
        owner = User.objects.get(username="lab")
        # Versions 1 and 2 in the order the history example lists them, oldest first.
        for example in reversed(EXAMPLES["history"]["items"]):
            definition = ActionDefinition.objects.create(
                repo=self.repo_row,
                path=example["path"],
                root_bytes=b"on: pull_request\n",
                approval_fingerprint=example["approval_fingerprint"],
                triggers=example["triggers"],
                runner_pools=example["runner_pools"],
                max_permissions=example["max_permissions"],
                **{key: example[key] for key in DEFINITION_FIELDS},
            )
            for pin in example["pins"]:
                ActionPin.objects.create(definition=definition, repo=self.repo_row, **pin)
            policy = ActionPolicy.objects.create(
                repo=self.repo_row,
                path=example["path"],
                version=example["version"],
                enabled=example["enabled"],
                definition=definition,
                approval_fingerprint=example["approval_fingerprint"],
                triggers=example["triggers"],
                runner_pools=example["runner_pools"],
                max_permissions=example["max_permissions"],
                author=owner,
            )
            self.ids[example["id"]] = policy.pk

    def get(self, client, path, data=None):
        response = client.get(path, data or {})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def normalized(self, row, example):
        """The live row with the database's ID and time replaced by the example's."""
        self.assertEqual(row["id"], self.ids[example["id"]])
        self.assertTrue(row["created_at"].endswith("Z"), row["created_at"])
        return dict(row, id=example["id"], created_at=example["created_at"])

    def check(self, action, data, **args):
        namespace = Namespace(action=action, id=self.repo_row.pk, before=None, **args)
        self.assertTrue(self.gp_actions.validate(namespace, data), data)

    def test_member_policy_reads_match_examples(self):
        self.seed()
        latest, older = EXAMPLES["history"]["items"]
        policy = self.ids[latest["id"]]

        listed = self.get(self.member, self.actions_url)
        self.check("actions_list", listed)
        self.assertEqual(
            [self.normalized(listed["items"][0], latest)], EXAMPLES["policies"]["items"]
        )

        detail = self.get(self.member, f"{self.actions_url}/{policy}")
        self.check("actions_show", detail, policy=policy)
        self.assertEqual(self.normalized(detail, latest), EXAMPLES["policy"])

        history = self.get(self.member, f"{self.actions_url}/{policy}/history")
        self.check("actions_history", history, policy=policy)
        self.assertEqual(history["next"], None)
        self.assertEqual(
            [
                self.normalized(row, example)
                for row, example in zip(history["items"], (latest, older), strict=True)
            ],
            EXAMPLES["history"]["items"],
        )
        paged = self.get(
            self.member, f"{self.actions_url}/{policy}/history", {"before": str(policy)}
        )
        self.assertEqual([row["version"] for row in paged["items"]], [older["version"]])

    def test_empty_list_matches_example(self):
        listed = self.get(self.member, self.actions_url)
        self.check("actions_list", listed)
        self.assertEqual(listed, EXAMPLES["policies_empty"])

    def test_required_jobs_match_examples_for_administrators_only(self):
        self.seed()
        empty = self.get(self.owner, self.actions_url + "/required_jobs", {"branch": "main"})
        self.check("actions_requirements", empty, branch="main")
        self.assertEqual(shape(empty), shape(EXAMPLES["requirements_empty"]))
        self.assertEqual(dict(empty, version=1), EXAMPLES["requirements_empty"])

        self.write(
            self.policy_url,
            branch="main",
            version=str(empty["version"]),
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )
        rule = self.get(self.owner, self.actions_url + "/required_jobs", {"branch": "main"})
        jobs = "\n".join(f"{row['path']}:{row['job']}" for row in EXAMPLES["requirements"]["jobs"])
        saved = self.write(
            self.actions_url + "/required_jobs",
            branch="main",
            version=str(rule["version"]),
            jobs=jobs,
            queue="false",
        )
        live = self.get(self.owner, self.actions_url + "/required_jobs", {"branch": "main"})
        self.assertEqual(live, saved)
        self.check("actions_requirements", live, branch="main")
        self.assertEqual(dict(live, version=3), EXAMPLES["requirements"])

        denied = self.member.get(self.actions_url + "/required_jobs", {"branch": "main"})
        self.assertEqual((denied.status_code, denied.json()), (403, EXAMPLES["forbidden"]))

    def test_errors_match_examples(self):
        missing = self.member.get(f"{self.actions_url}/999999")
        self.assertEqual((missing.status_code, missing.json()), (404, EXAMPLES["not_found"]))
        self.assertEqual(self.client.get(self.actions_url).status_code, 401)

    def test_public_manifest_matches_example_shape_and_pins(self):
        live = self.client.get("/api/v1/actions/manifest").json()
        self.check("actions_manifest", live)
        example = copy.deepcopy(EXAMPLES["manifest"])
        self.assertEqual(live.keys(), example.keys())
        for key in ("schema", "schema_version", "execution_enabled", "redistribution_enabled"):
            self.assertEqual(live[key], example[key], key)
        self.assertEqual(shape(live["worker_runtime"]), shape(example["worker_runtime"]))
        # Reviewed pins change only with a deliberate review, so the examples must match exactly.
        for pin in example["reviewed_action_pins"]:
            self.assertIn(pin, live["reviewed_action_pins"])
        # Capability text changes every milestone; only identity, status and shape are pinned.
        by_id = {row["id"]: row for row in live["capabilities"]}
        for row in example["capabilities"]:
            self.assertEqual(shape(by_id[row["id"]]).keys(), shape(row).keys())
            self.assertEqual(by_id[row["id"]]["status"], row["status"])
            self.assertEqual(type(by_id[row["id"]]["evidence"]), type(row["evidence"]))
