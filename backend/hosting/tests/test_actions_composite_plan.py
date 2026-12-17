"""Nested action authorizations in immutable job plans."""

from django.test import override_settings

from hosting.actions import bundles, workers
from hosting.models import ActionRun

from .test_actions_m1 import ActionsM1Case
from .test_reviews import key

ROOT = ".github/workflows/main.yml"
REMOTE = "example/lifecycle@v1"
LEAF = """name: Leaf
description: Leaf
runs:
  using: node20
  main: main.js
"""
MAIN = """on: workflow_dispatch
jobs:
  call:
    uses: ./.github/workflows/called.yml
  other:
    runs-on: ubuntu-latest
    steps:
      - uses: ./other
"""
CALLED = """on: workflow_call
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: ./outer
      - uses: ./outer
"""


def composite(*uses):
    header = "name: Composite\ndescription: Call children\nruns:\n  using: composite\n  steps:\n"
    return header + "".join(f"    - uses: {ref}\n" for ref in uses)


@override_settings(ACTIONS_ENABLED=True)
class CompositePlanTests(ActionsM1Case):
    def setUp(self):
        super().setUp()
        workers.enroll_pool(
            name="linux",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo["id"]],
            image_digest="a" * 64,
            enabled=True,
        )

    def register(self, commit="1", archive=None):
        return bundles.register_bundle(
            repository="example/lifecycle",
            requested_ref="v1",
            ref_kind="tag",
            resolved_commit=commit * 40,
            archive_bytes=archive
            or bundles.pack_files_tar_gz(
                {"action.yml": LEAF, "main.js": "console.log('original')"}
            ),
            reviewed_by=self.owner_user,
        )

    def approve(self, remote=REMOTE):
        self.commit_files(
            {
                ROOT: MAIN,
                ".github/workflows/called.yml": CALLED,
                "outer/action.yml": composite("./inner", "./inner"),
                "inner/action.yaml": composite(remote, remote),
                "other/action.yml": composite("./leaf"),
                "leaf/action.yml": LEAF,
                "leaf/main.js": "console.log('leaf')",
            }
        )
        response = self.approve_req(ROOT)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["id"]

    def action_post(self, path, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.post(self.owner, f"{self.actions_url}/{path}", request_id=key(), **fields)

    def test_called_job_keeps_only_its_reachable_children_on_dispatch_and_rerun(self):
        bundle = self.register()
        policy = self.approve()
        preview = self.validate_req(ROOT).json()
        self.assertNotIn("action_references", preview)
        digests = {
            dep["file"]: dep["content_tree_sha256"]
            for dep in preview["local_dependencies"]
            if dep["kind"] == "local_action"
        }
        response = self.action_post(f"{policy}/dispatch", ref="main", inputs={})
        self.assertEqual(response.status_code, 200, response.content)
        run = ActionRun.objects.get(pk=response.json()["id"])
        attempt = run.attempts.get()
        resolved = bundles.resolve_remote_action(REMOTE)
        self.assertEqual(resolved["bundle_id"], bundle.pk)
        expected = {
            "outer": {
                "./inner": {
                    "uses": "./inner",
                    "action_kind": "local",
                    "local_path": "inner",
                    "expected_content_sha256": digests["inner/action.yaml"],
                }
            },
            "inner": {
                REMOTE: {"uses": REMOTE, "action_kind": "remote", "resolved_action": resolved}
            },
        }
        self.assertEqual(attempt.jobs.get(job_id="call/build").plan["composite_actions"], expected)
        other = attempt.jobs.get(job_id="other").plan["composite_actions"]
        self.assertEqual(set(other), {"other"})
        self.assertEqual(set(other["other"]), {"./leaf"})
        response = self.action_post(f"runs/{run.pk}/cancel")
        self.assertEqual(response.status_code, 200, response.content)
        self.register("2", bundles.pack_files_tar_gz({"action.yml": LEAF, "main.js": "throw 1"}))
        current = bundles.resolve_remote_action(REMOTE)
        self.assertNotEqual(current["resolved_commit"], resolved["resolved_commit"])
        self.assertNotEqual(current["content_sha256"], resolved["content_sha256"])
        response = self.action_post(f"runs/{run.pk}/rerun")
        self.assertEqual(response.status_code, 200, response.content)
        rerun = run.attempts.exclude(pk=attempt.pk).get()
        self.assertEqual(rerun.jobs.get(job_id="call/build").plan["composite_actions"], expected)

    def test_nested_reviewed_pin_without_bundle_blocks_dispatch(self):
        policy = self.approve("actions/checkout@11d5960a326750d5838078e36cf38b85af677262")
        response = self.action_post(f"{policy}/dispatch", ref="main", inputs={})
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "actions_bundle_unreviewed")
        self.assertFalse(ActionRun.objects.exists())

    def test_replacing_nested_bundle_or_moving_tag_requires_new_approval(self):
        original = self.register()
        policy = self.approve()
        changed = bundles.pack_files_tar_gz({"action.yml": LEAF, "main.js": "console.log('new')"})
        for commit, archive in (("1", changed), ("2", original.archive_bytes)):
            self.register(commit, archive)
            response = self.action_post(f"{policy}/dispatch", ref="main", inputs={})
            self.assertEqual(response.status_code, 409, response.content)
            self.assertEqual(response.json()["code"], "actions_approval_mismatch")
        self.assertFalse(ActionRun.objects.exists())
