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
from .test_reviews import key as request_key

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = json.loads((ROOT / "wiki/fixtures/actions.json").read_text())
RUNNER_WORKFLOW = """name: Runner
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: {selection}
    steps:
      - run: echo runner
"""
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


class PolicyWriteCliTests(m1.ActionsM1Case):
    """Validate, approve and disable through the Node validator, as the CLI receives them.

    Live commits and database IDs differ from the examples, so each comparison replaces only
    those values. File digests, tree IDs, pins and fingerprints come from identical file bytes and
    must match exactly.
    """

    path = ".github/workflows/ci.yml"

    def setUp(self):
        super().setUp()
        self.cli = cli_validator()

    def send(self, route, client=None, **body):
        return (client or self.owner).post(
            f"{self.actions_url}/{route}", json.dumps(body), content_type="application/json"
        )

    def preview(self, path, ref, example, **fields):
        response = self.send("validate", path=path, ref=ref)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        args = Namespace(
            action="actions_validate",
            id=self.repo_row.pk,
            path=path,
            ref=ref,
            account=None,
            anonymous=False,
        )
        self.assertTrue(self.cli.validate(args, data), data)
        self.assertIn(data["source_commit"], self.cli.human(args, data))
        expected = EXAMPLES[example]
        self.assertEqual(dict(data, source_commit=expected["source_commit"], **fields), expected)
        return data

    def written(self, action, data, example, **args):
        namespace = Namespace(action=action, id=self.repo_row.pk, **args)
        self.assertTrue(self.cli.validate(namespace, data), data)
        self.assertIn(data["approval_fingerprint"], self.cli.human(namespace, data))
        expected = EXAMPLES[example]
        normalized = {key: expected[key] for key in ("id", "version", "created_at")}
        self.assertEqual(
            dict(data, source_commit=expected["source_commit"], **normalized), expected
        )

    def refused(self, response, status, example):
        self.assertEqual((response.status_code, response.json()), (status, EXAMPLES[example]))

    def args(self, path, ref):
        return Namespace(
            action="actions_validate",
            id=self.repo_row.pk,
            path=path,
            ref=ref,
            account=None,
            anonymous=False,
        )

    def validated(self, path, ref):
        response = self.send("validate", path=path, ref=ref)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(self.cli.validate(self.args(path, ref), data), data)
        return data

    def test_unsupported_runner_selection_preserves_repeated_labels(self):
        workflow = m1.CALLEE_WORKFLOW.replace("ubuntu-latest", "[self-hosted, self-hosted]")
        commit = self.commit_files({self.path: workflow})
        response = self.send("validate", path=self.path, ref=commit)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["status"], "unsupported")
        self.assertEqual(data["jobs"][0]["runs_on"], ["self-hosted", "self-hosted"])
        args = Namespace(action="actions_validate", id=self.repo_row.pk, path=self.path, ref=commit)
        self.assertTrue(self.cli.validate(args, data), data)
        self.assertIn("runs-on self-hosted, self-hosted", self.cli.human(args, data))

    def test_unmapped_runner_selections_keep_their_diagnostics(self):
        """Every selection shape the validator echoes reaches gp with its report intact."""
        unique = [f"pool{n}" for n in range(65)]
        cases = [
            ("repeat", ["ubuntu-latest"] * 65, ", ".join(["ubuntu-latest"] * 65)),
            ("unique", unique, ", ".join(unique)),
            ("wide", "a" * 256, "a" * 256),
            ("blank", " ", '" "'),
            ("padded", ["linux", " gpu"], 'linux, " gpu"'),
            ("ordinary", ["self-hosted", "linux"], "self-hosted, linux"),
        ]
        for name, runs_on, shown in cases:
            with self.subTest(name):
                path = f".github/workflows/{name}.yml"
                workflow = RUNNER_WORKFLOW.format(selection=json.dumps(runs_on))
                data = self.validated(path, self.commit_files({path: workflow}))
                self.assertEqual(data["status"], "unsupported")
                self.assertEqual(data["jobs"][0]["runs_on"], runs_on)
                labels = [runs_on] if isinstance(runs_on, str) else runs_on
                self.assertEqual(data["runner_pools"], sorted(set(labels)))
                self.assertEqual(
                    [
                        (d["line"], d["column"], d["path"], d["kind"], d["code"])
                        for d in data["diagnostics"]
                    ],
                    [(6, 14, "jobs.build.runs-on", "unsupported", "runner-label")],
                )
                out = self.cli.human(self.args(path, data["source_commit"]), data)
                self.assertIn(f"  build  runs-on {shown}\n", out)
                self.assertIn(f"  {path}:6:14  unsupported  runner-label", out)
                self.assertIn("Approval is refused while the status is unsupported.", out)
                self.assertNotIn("To approve", out)

    def test_empty_runner_labels_leave_no_selection(self):
        path = ".github/workflows/empty.yml"
        workflow = RUNNER_WORKFLOW.format(selection='["", ""]')
        data = self.validated(path, self.commit_files({path: workflow}))
        self.assertIsNone(data["jobs"][0]["runs_on"])
        self.assertEqual(data["runner_pools"], [])
        out = self.cli.human(self.args(path, data["source_commit"]), data)
        self.assertIn("runs-on none", out)

    def test_validate_approve_and_disable_responses_match_examples(self):
        files = {
            self.path: m1.VALID_WORKFLOW,
            ".github/actions/greet/action.yml": m1.LOCAL_ACTION_V1,
        }
        first = self.commit_files(files)
        self.preview(self.path, first, "preview_initial")
        receipt = request_key()
        approved = self.send("approve", path=self.path, ref=first, version="0", request_id=receipt)
        self.assertEqual(approved.status_code, 200, approved.content)
        original = approved.json()
        namespace = Namespace(
            action="actions_approve", id=self.repo_row.pk, path=self.path, oid=first, version="0"
        )
        self.assertTrue(self.cli.validate(namespace, original))
        replay = self.send("approve", path=self.path, ref=first, version="0", request_id=receipt)
        self.assertEqual(replay.json(), original)
        conflict = self.send("approve", path=self.path, ref=first, version="1", request_id=receipt)
        self.refused(conflict, 409, "request_id_conflict")

        second = self.commit_files({".github/actions/greet/action.yml": m1.LOCAL_ACTION_V2})
        current = EXAMPLES["preview"]["current_policy"]
        live = {
            "id": original["id"],
            "version": 1,
            "enabled": True,
            "approval_fingerprint": original["approval_fingerprint"],
            "source_commit": first,
            "matches_active_approval": False,
        }
        preview = self.preview(self.path, "main", "preview", current_policy=current)
        self.assertEqual(preview["source_commit"], second)
        self.assertEqual(preview["current_policy"], live)
        # A moving branch previews the same commit; approval takes only the exact commit.
        self.preview(self.path, second, "preview", current_policy=current)

        self.refused(
            self.send("approve", path=self.path, ref=second, version="0", request_id=request_key()),
            409,
            "policy_changed",
        )
        response = self.send(
            "approve", path=self.path, ref=second, version="1", request_id=request_key()
        )
        self.assertEqual(response.status_code, 200, response.content)
        policy = response.json()
        self.assertEqual(policy["approval_fingerprint"], preview["approval_fingerprint"])
        self.written("actions_approve", policy, "approved", path=self.path, oid=second, version="1")
        matched = self.send("validate", path=self.path, ref=second).json()
        self.assertTrue(matched["current_policy"]["matches_active_approval"])

        self.refused(
            self.send(
                "approve",
                client=self.member,
                path=self.path,
                ref=second,
                version="2",
                request_id=request_key(),
            ),
            403,
            "forbidden",
        )
        self.refused(
            self.send("validate", client=self.member, path=self.path, ref=second), 403, "forbidden"
        )

        response = self.send(f"{policy['id']}/disable", request_id=request_key())
        self.assertEqual(response.status_code, 200, response.content)
        disabled = response.json()
        self.written("actions_disable", disabled, "disabled", policy=policy["id"])
        self.refused(
            self.send(f"{policy['id']}/disable", request_id=request_key()), 409, "policy_changed"
        )
        self.refused(
            self.send(f"{disabled['id']}/disable", request_id=request_key()), 409, "policy_disabled"
        )

    def test_invalid_and_unsupported_reports_match_examples(self):
        commit = self.commit_files(
            {
                ".github/workflows/svc.yml": m1.UNSUPPORTED_SKIPPED_WORKFLOW,
                ".github/workflows/node.yml": m1.NODE_WORKFLOW,
                "local/action.yml": m1.NODE_ACTION_ESCAPING,
            }
        )
        invalid = self.preview(".github/workflows/node.yml", commit, "preview_invalid")
        self.assertEqual(invalid["status"], "invalid")
        unsupported = self.preview(".github/workflows/svc.yml", "main", "preview_unsupported")
        self.assertEqual(unsupported["status"], "unsupported")
        self.refused(
            self.send(
                "approve",
                path=".github/workflows/svc.yml",
                ref=commit,
                version="0",
                request_id=request_key(),
            ),
            400,
            "approve_unsupported",
        )
        missing = self.send("validate", path=".github/workflows/none.yml", ref=commit)
        example = EXAMPLES["workflow_not_found"]
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(
            missing.json(),
            dict(example, detail=example["detail"].replace("6" * 40, commit)),
        )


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
