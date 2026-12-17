"""Exercise reviewed composite edges through the worker with a synthetic sandbox."""

import hashlib
import io
import shutil
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import actions_runtime, executor  # noqa: E402

JS = """runs:
  using: node20
  main: main.js
  post: post.js
"""
OUTER = """outputs:
  result:
    value: ${{ steps.second.outputs.value }}
runs:
  using: composite
  steps:
    - if: false
      uses: ./inner
    - id: first
      uses: ./inner
      with:
        arg: ${{ inputs.start }}
    - id: second
      if: steps.first.outputs.value == 'one!'
      uses: ./inner
      with:
        arg: ${{ steps.first.outputs.value }}
"""
INNER = """outputs:
  value:
    value: ${{ steps.js.outputs.word }}
runs:
  using: composite
  steps:
    - id: js
      uses: ./js
      env:
        ARG: ${{ inputs.arg }}
      with:
        text: ${{ inputs.arg }}
"""


def composite(ref, count=1):
    return "runs:\n  using: composite\n  steps:\n" + f"    - uses: {ref}\n" * count


SHELL = "runs:\n  using: composite\n  steps:\n    - run: echo ok"


class CompositeExecutorTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ws = Mock()
        self.ws._cancelled = threading.Event()
        self.ws.request_cancel.side_effect = self.ws._cancelled.set
        self.ws.export_workspace_dir.side_effect = lambda rel, dest: shutil.copytree(
            self.root / rel, dest
        )
        self.ws.run_shell_step.return_value = (0, None, "", {}, False)
        self.edges = {}
        self.client = Mock(base_url="")
        self.client.request_permit.return_value = {
            "permit_id": "p",
            "grants": {"secrets": {"KEY": "hidden"}},
        }
        self.client.observe.return_value = {}

    def local(self, path, metadata, parent=None):
        directory = self.root / path
        directory.mkdir(exist_ok=True)
        (directory / "action.yml").write_text(metadata)
        for name in ("pre.js", "main.js", "post.js"):
            (directory / name).touch()
        desc = {
            "uses": "./" + path,
            "action_kind": "local",
            "local_path": path,
            "expected_content_sha256": actions_runtime.hash_workspace_action_dir(self.root, path),
        }
        if parent:
            self.edges.setdefault(parent, {})[desc["uses"]] = desc
        return desc

    def execute(self, *actions):
        steps = [
            dict(action, ordinal=i, id=f"s{i}", name="outer", with_inputs={"start": "one"})
            for i, action in enumerate(actions, 1)
        ]
        plan = {"steps": steps, "limits": {"job_timeout_seconds": 30}}
        if self.edges:
            plan["composite_actions"] = self.edges
        executor.execute_claimed_job(
            self.client,
            claim_info={"claim_id": "c", "job_digest": "d", "plan": plan},
            machine_id="m",
            scope_id="s",
            scratch_root=self.root,
            workspace_factory=lambda *_: self.ws,
        )
        self.ws.teardown.assert_called_once()
        return [
            call.kwargs["payload"]
            for call in self.client.observe.call_args_list
            if call.kwargs["kind"] == "step_end"
        ]

    def test_nested_outputs_and_private_post_state(self):
        outer = self.local("outer", OUTER)
        self.local("inner", INNER, "outer")
        self.local("js", JS, "inner")
        posts = []

        def launch(argv, env, ordinal, **kwargs):
            text = env["INPUT_TEXT"]
            self.assertEqual(env["ARG"], text)
            if argv[-1].endswith("/post.js"):
                posts.append((text, env["STATE_file"], env["STATE_stdout"]))
                return 0, None, "", {}, False
            self.assertEqual(ordinal, 1)
            return (
                0,
                None,
                f"::save-state name=stdout::{text}\n::set-output name=word::{text}!\nhidden\n",
                {"GITHUB_STATE": f"file={text}"},
                False,
            )

        self.ws.run_shell_step.side_effect = launch
        results = self.execute(outer)
        self.assertEqual(results[0]["exit_code"], 0, results)
        self.assertEqual(results[0]["outputs"], {"result": "one!!"})
        self.assertEqual(results[0]["log"], "***\n***\n")
        self.assertEqual(posts, [("one!",) * 3, ("one",) * 3])
        self.assertEqual(self.ws.export_workspace_dir.call_count, 5)
        self.assertTrue(
            all(not c.kwargs["action_dir"].exists() for c in self.ws.run_shell_step.call_args_list)
        )

    def test_setup_exports_cross_composite_boundaries_once(self):
        outer = self.local(
            "outer",
            composite("./setup")
            + """    - uses: ./consumer
      with:
        text: ${{ env.FILE }}-${{ env.STDOUT }}
""",
        )
        self.local("setup", composite("./js"), "outer")
        self.local("js", JS.split("  post:")[0], "setup")
        self.local("consumer", JS.split("  post:")[0], "outer")
        follow = self.local("follow", SHELL)
        self.ws.run_shell_step.side_effect = [
            (
                0,
                None,
                "::set-env name=STDOUT::yes\n::add-path::/bar\n",
                {"GITHUB_ENV": "FILE=ok\nGITHUB_SHA=wrong", "GITHUB_PATH": "/foo\n"},
                False,
            ),
            (0, None, "", {}, False),
            (0, None, "", {}, False),
        ]
        main, later = self.execute(outer, follow)
        self.assertEqual([main["exit_code"], later["exit_code"]], [0, 0])
        _, consumer, following = self.ws.run_shell_step.call_args_list
        self.assertEqual(consumer.kwargs["env"]["INPUT_TEXT"], "ok-yes")
        for launch in (consumer, following):
            env = launch.kwargs["env"]
            self.assertEqual(env["FILE"], "ok")
            self.assertEqual(env["STDOUT"], "yes")
            self.assertNotEqual(env["GITHUB_SHA"], "wrong")
            self.assertEqual(env["PATH"], "/bar:/foo:/usr/local/bin:/usr/bin:/bin")

    def test_commented_literals_match_only_the_approved_scalar(self):
        outer = self.local(
            "outer",
            composite("./inner # leaf")
            + """    - id: second
      uses: "./inner" # same leaf
    - uses: './inner #two' # hash is part of the path
""",
        )
        self.local("inner", SHELL, "outer")
        self.local("inner #two", SHELL, "outer")
        (main,) = self.execute(outer)
        self.assertEqual(main["exit_code"], 0, main)
        dirs = [call.kwargs["action_dir"].name for call in self.ws.run_shell_step.call_args_list]
        self.assertEqual(dirs, ["inner", "inner", "inner #two"])

    def test_unbound_edges_are_refused_before_export(self):
        outer = self.local("outer", composite("./js"))
        js = self.local("js", JS, "outer")
        for edges in (
            {},
            {"other": {"./js": js}},
            {"outer": {"./other": js}},
            {"outer": {"./js": dict(js, uses="./other")}},
            {"outer": {"./js": dict(js, local_path="other")}},
            {"outer": {"./js": dict(js, expected_content_sha256="")}},
        ):
            with self.subTest(edges=edges):
                self.edges = edges
                self.ws.reset_mock()
                self.client.reset_mock()
                (result,) = self.execute(outer)
                self.assertIn("actions_nested_uses_unsupported", result["log"])
                self.assertEqual(self.ws.export_workspace_dir.call_count, 1)
                self.ws.run_shell_step.assert_not_called()

    def test_repeated_child_is_reverified_and_post_uses_first_snapshot(self):
        outer = self.local("outer", composite("./js", 2))
        self.local("js", JS, "outer")

        def launch(argv, action_dir, **kwargs):
            self.assertEqual((action_dir / "main.js").read_text(), "")
            (self.root / "js/main.js").write_text("changed")
            return 0, None, "", {}, False

        self.ws.run_shell_step.side_effect = launch
        main, post = self.execute(outer)
        self.assertIn("actions_local_modified_after_checkout", main["log"])
        self.assertEqual(post["phase"], "post")
        self.assertEqual(self.ws.run_shell_step.call_count, 2)

    def test_child_failure_stops_siblings_but_runs_cleanup(self):
        outer = self.local("outer", composite("./js", 2))
        self.local("js", JS.replace("  post:", "  post-if: failure()\n  post:"), "outer")
        self.ws.run_shell_step.side_effect = [(3, None, "", {}, False), (0, None, "", {}, False)]
        main, post = self.execute(outer)
        self.assertEqual(main["exit_code"], 3)
        self.assertEqual(post["phase"], "post")
        self.assertEqual(self.ws.export_workspace_dir.call_count, 2)

    def test_parent_secrets_context_is_unavailable(self):
        outer = self.local("outer", INNER.replace("inputs.arg", "secrets.KEY"))
        self.local("js", JS, "outer")
        (main,) = self.execute(outer)
        self.assertIn("actions_expression_error", main["log"])
        self.assertNotIn("hidden", main["log"])
        self.ws.run_shell_step.assert_not_called()

    def test_depth_stops_recursive_edge(self):
        outer = self.local("outer", composite("./outer"), "outer")
        (main,) = self.execute(outer)
        self.assertIn("actions_composite_depth_exceeded", main["log"])
        self.assertEqual(
            self.ws.export_workspace_dir.call_count, actions_runtime.MAX_COMPOSITE_DEPTH + 1
        )

    def test_call_budget_spans_outer_steps(self):
        outer = self.local("outer", composite("./child", 129))
        self.local("child", SHELL, "outer")
        first, second = self.execute(outer, outer)
        self.assertEqual(first["exit_code"], 0)
        self.assertIn("actions_nested_call_limit", second["log"])
        self.assertEqual(self.ws.run_shell_step.call_count, 256)

    def test_cancel_between_children(self):
        outer = self.local("outer", composite("./child", 2))
        self.local("child", SHELL, "outer")

        def launch(**kwargs):
            self.ws.request_cancel()
            return 0, None, "", {}, False

        self.ws.run_shell_step.side_effect = launch
        (main,) = self.execute(outer)
        self.assertTrue(main["cancelled"])
        self.ws.run_shell_step.assert_called_once()

    def test_remaining_deadline_applies_to_every_launch(self):
        outer = self.local("outer", composite("./child", 3))
        self.local("child", SHELL, "outer")
        clock = Mock()
        clock.monotonic.return_value = 0

        def launch(**kwargs):
            clock.monotonic.return_value += 18
            return 0, None, "", {}, False

        self.ws.run_shell_step.side_effect = launch
        with patch.object(executor, "time", clock):
            (main,) = self.execute(outer)
        self.assertTrue(main["cancelled"])
        self.assertEqual(
            [c.kwargs["timeout_seconds"] for c in self.ws.run_shell_step.call_args_list], [30, 12]
        )

    def remote(self, metadata):
        ref = "org/tool/sub@v1"
        outer = self.local("outer", composite(ref))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            for name, data in (("action.yml", metadata.encode()), ("main.js", b"")):
                entry = tarfile.TarInfo("root/sub/" + name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        archive_bytes = buf.getvalue()
        resolved = {
            "bundle_id": 1,
            "uses": ref,
            "repository": "org/tool",
            "subpath": "sub",
            "requested_ref": "v1",
            "ref_kind": "tag",
            "resolved_commit": "a" * 40,
            "content_sha256": hashlib.sha256(archive_bytes).hexdigest(),
            "runtime": "node20",
            "license": "",
        }
        self.edges["outer"] = {
            ref: {"uses": ref, "action_kind": "remote", "resolved_action": resolved}
        }

        def fetch(origin, token, digest, dest, *, timeout):
            return actions_runtime.verify_and_extract_bundle(archive_bytes, digest, dest)

        self.enterContext(patch.object(actions_runtime, "fetch_verified_bundle", side_effect=fetch))
        return outer, resolved

    def test_remote_child_uses_verified_subpath(self):
        outer, _ = self.remote(JS)
        (main,) = self.execute(outer)
        self.assertEqual(main["exit_code"], 0, main)
        self.assertEqual(self.ws.run_shell_step.call_args.kwargs["action_dir"].name, "sub")

    def test_wrong_remote_digest(self):
        outer, resolved = self.remote(JS)
        resolved["content_sha256"] = "b" * 64
        (main,) = self.execute(outer)
        self.assertIn("actions_bundle_digest_mismatch", main["log"])
        self.ws.run_shell_step.assert_not_called()

    def test_remote_composite_cannot_borrow_local_edges(self):
        outer, _ = self.remote(composite("./js"))
        self.local("js", JS, "outer")
        (main,) = self.execute(outer)
        self.assertIn("actions_nested_uses_unsupported", main["log"])
        self.ws.run_shell_step.assert_not_called()

    def test_remote_shell_composite(self):
        outer, _ = self.remote(SHELL)
        (main,) = self.execute(outer)
        self.assertEqual(main["exit_code"], 0, main)
        self.assertEqual(self.ws.run_shell_step.call_args.kwargs["script"], "echo ok")

    def test_child_file_output_preserves_multiline_value_without_extra_keys(self):
        outer = self.local("outer", INNER.replace("inputs.arg", "inputs.start"))
        self.local("js", JS, "outer")
        self.ws.run_shell_step.side_effect = [
            (
                0,
                None,
                "",
                {"GITHUB_OUTPUT": "word<<END\nfirst\nother=second\nEND\nprivate=unused"},
                False,
            ),
            (0, None, "", {}, False),
        ]
        main, _ = self.execute(outer)
        self.assertEqual(main["outputs"], {"value": "first\nother=second"})

    def test_stop_commands_and_pre_state_across_processes(self):
        outer = self.local("outer", composite("./js"))
        self.local("js", JS.replace("  main:", "  pre: pre.js\n  main:"), "outer")
        self.ws.run_shell_step.side_effect = [
            (0, None, "::save-state name=x::pre\n::stop-commands::resume\n", {}, False),
            (0, None, "::save-state name=x::ignored\n::resume::\n", {}, False),
            (0, None, "", {}, False),
        ]
        main, post = self.execute(outer)
        self.assertEqual(main["exit_code"], 0)
        self.assertEqual(post["phase"], "post")
        pre, main_call, post_call = self.ws.run_shell_step.call_args_list
        self.assertTrue(pre.kwargs["argv"][-1].endswith("/pre.js"))
        self.assertEqual(main_call.kwargs["env"]["STATE_x"], "pre")
        self.assertEqual(post_call.kwargs["env"]["STATE_x"], "pre")

    def test_post_start_cancellation_prevents_launch(self):
        outer = self.local("outer", composite("./js"))
        self.local("js", JS, "outer")

        def observe(*args, kind, payload, **kwargs):
            return {"cancel_requested": kind == "step_start" and payload.get("phase") == "post"}

        self.client.observe.side_effect = observe
        main, post = self.execute(outer)
        self.assertEqual(main["exit_code"], 0)
        self.assertTrue(post["cancelled"])
        self.ws.run_shell_step.assert_called_once()

    def test_remote_reference_must_match_resolution(self):
        outer, resolved = self.remote(JS)
        resolved["uses"] = "org/different@v1"
        (main,) = self.execute(outer)
        self.assertIn("actions_nested_uses_unsupported", main["log"])
        self.ws.run_shell_step.assert_not_called()

    def test_explicit_environment_reaches_child_expressions(self):
        outer = self.local(
            "outer", composite("./child") + "      env:\n        ARG: ${{ inputs.start }}\n"
        )
        self.local("child", SHELL.replace("echo ok", "echo ${{ env.ARG }}"), "outer")
        (main,) = self.execute(outer)
        self.assertEqual(main["exit_code"], 0, main)
        self.assertEqual(self.ws.run_shell_step.call_args.kwargs["script"], "echo one")
