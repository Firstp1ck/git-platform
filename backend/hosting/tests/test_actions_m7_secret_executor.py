"""M7h2: the executor exposes delivered secrets to templates, masks them and keeps them off argv."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import executor  # noqa: E402
from workers.actions.confinement import IsolatedJobWorkspace  # noqa: E402

MULTI = "multi-Secret-7Q\nsecond-line-9Z"
SINGLE = "single-Secret-42X"
TOKEN = "ghs_jobtoken_5551"
DIRNAME = "wd-Secret-77"


def _ctx(**extra):
    return {
        "github": {},
        "env": {},
        "steps": {},
        "secrets": executor.delivered_secrets({"secrets": {"SINGLE": SINGLE}}, TOKEN),
        "failed": False,
        "cancelled": False,
        **extra,
    }


class SecretContextTests(SimpleTestCase):
    def test_delivered_secrets_keeps_strings_and_sets_the_job_token(self):
        grants = {"secrets": {"A": "1", "B": 2, 3: "x", "GITHUB_TOKEN": "spoofed", "C": None}}
        self.assertEqual(executor.delivered_secrets(grants, TOKEN), {"A": "1", "GITHUB_TOKEN": TOKEN})
        self.assertEqual(executor.delivered_secrets({"secrets": ["A"]}, TOKEN), {"GITHUB_TOKEN": TOKEN})
        self.assertEqual(executor.delivered_secrets({}, ""), {"GITHUB_TOKEN": ""})

    def test_templates_read_secrets_case_insensitively(self):
        ctx = _ctx()
        text = "${{ secrets.SINGLE }}|${{ secrets.single }}|${{ secrets['Single'] }}|${{ secrets.GITHUB_TOKEN }}"
        self.assertEqual(executor.interpolate_template(text, ctx), f"{SINGLE}|{SINGLE}|{SINGLE}|{TOKEN}")
        self.assertEqual(executor.interpolate_template("[${{ secrets.MISSING }}]", ctx), "[]")

    def test_continue_on_error_reads_secrets(self):
        """Review round 1 (Sol, at eb8665d): GitHub offers secrets in step continue-on-error."""
        self.assertTrue(executor.continue_on_error(f"${{{{ secrets.SINGLE == '{SINGLE}' }}}}", _ctx()))
        self.assertFalse(executor.continue_on_error("${{ secrets.SINGLE == 'other' }}", _ctx()))

    def test_conditions_and_environment_urls_have_no_secrets_context(self):
        ctx = _ctx()
        with self.assertRaises(executor.StepExpressionError):
            executor.evaluate_step_condition("secrets.SINGLE != ''", ctx)
        self.assertFalse(executor.condition_or_false("secrets.SINGLE != ''", ctx))
        self.assertIsNone(executor.evaluate_environment_url("https://x.test/${{ secrets.SINGLE }}", ctx, set()))
        self.assertEqual(
            executor.evaluate_environment_url("https://x.test/${{ github.job }}", _ctx(github={"job": "a"}), set()),
            "https://x.test/a",
        )

    def test_outputs_that_reveal_a_mask_are_dropped(self):
        masks = {SINGLE, "second-line-9Z"}
        outputs = {"plain": "ok", "whole": SINGLE, "part": "x second-line-9Z y", SINGLE: "name", "_annotations": "ok"}
        # A step cannot pass anything as `_annotations`; only the processor's annotations travel there.
        self.assertEqual(executor.observed_step_outputs(outputs, masks), {"plain": "ok"})
        self.assertEqual(
            executor.observed_step_outputs(outputs, masks, [{"level": "warning"}]),
            {"plain": "ok", "_annotations": [{"level": "warning"}]},
        )
        ctx = _ctx(steps={"s": {"outputs": {"v": "second-line-9Z"}}})
        templates = {"a": "${{ secrets.SINGLE }}", "b": "${{ steps.s.outputs.v }}", "c": "fine"}
        self.assertEqual(executor.evaluate_job_outputs(templates, ctx, masks), {"c": "fine"})


class _FakeClient:
    """Answers the control-plane calls `execute_claimed_job` makes and records what it is told."""

    def __init__(self, grants):
        self.grants = grants
        self.observed = []

    def request_permit(self, claim_id, **_kw):
        return {"permit_id": "permit-1", "grants": self.grants}

    def observe(self, claim_id, *, kind, payload, **_kw):
        self.observed.append((kind, payload))
        return {"ok": True}

    def heartbeat(self, claim_id, **_kw):
        return {}


class _InspectedWorkspace(IsolatedJobWorkspace):
    """Records any host file under the script directory that holds a secret after each step."""

    leaks = []

    def run_shell_step(self, **kw):
        result = super().run_shell_step(**kw)
        for path in self.script_root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                data = path.read_bytes()
                if any(value.encode() in data for value in (SINGLE, "second-line-9Z", TOKEN, DIRNAME)):
                    type(self).leaks.append(str(path))
        return result


class SecretExecutionTests(SimpleTestCase):
    """A live confined job: requires bwrap and a systemd user session, like the M2 confinement tests."""

    def test_secrets_reach_the_step_masked_and_never_appear_in_argv_or_on_disk(self):
        steps = [
            {
                "ordinal": 1,
                "id": "s1",
                "name": "use",
                "env": {"STEP_SECRET": "${{ secrets.SINGLE }}"},
                "run": (
                    'echo "val=${{ secrets.SINGLE }}"\n'
                    'echo "lower=${{ secrets.single }}"\n'
                    'echo "job=$JOB_SECRET"\n'
                    'echo "gh=${{ secrets.GITHUB_TOKEN }}"\n'
                    "echo 'multi=${{ secrets.MULTI }}'\n"
                    'echo "missing=[${{ secrets.MISSING }}]"\n'
                    'echo "out=${{ secrets.SINGLE }}" >> "$GITHUB_OUTPUT"\n'
                    'echo "second=second-line-9Z" >> "$GITHUB_OUTPUT"\n'
                    'echo "plain=ok" >> "$GITHUB_OUTPUT"\n'
                    'echo "_annotations=${{ secrets.SINGLE }}" >> "$GITHUB_OUTPUT"\n'
                    'echo "::warning file=${{ secrets.SINGLE }}::warned"\n'
                ),
            },
            {
                "ordinal": 2,
                "id": "s2",
                "name": "check",
                "env": {"STEP_SECRET": "${{ secrets.SINGLE }}"},
                "run": (
                    'test "$STEP_SECRET" = "${{ secrets.SINGLE }}"\n'
                    'test "$JOB_SECRET" = "${{ secrets.SINGLE }}"\n'
                    'test "${{ steps.s1.outputs.out }}" = "${{ secrets.SINGLE }}"\n'
                    "echo checked\n"
                ),
            },
            {
                "ordinal": 3,
                "id": "s3",
                "name": "directory",
                "working_directory": "${{ secrets.DIRNAME }}",
                "continue_on_error": "${{ secrets.DIRNAME != '' }}",
                "run": "pwd\nexit 3\n",
            },
        ]
        plan = {
            "limits": {"vcpus": 1, "memory_mib": 256, "pids_max": 64, "scratch_mib": 8, "egress_policy": "deny"},
            "env": {"JOB_SECRET": "${{ secrets.SINGLE }}"},
            "steps": steps,
            "job_outputs": {"leak": "${{ secrets.SINGLE }}", "part": "${{ steps.s1.outputs.second }}", "ok": "fine"},
            "repository": "owner/repo",
            "job_id": "build",
        }
        client = _FakeClient({"github_token": TOKEN, "secrets": {"SINGLE": SINGLE, "MULTI": MULTI, "DIRNAME": DIRNAME}})
        launched = []
        real_popen = subprocess.Popen

        class RecordingPopen(real_popen):
            def __init__(self, args, *a, **kw):
                launched.append([str(arg) for arg in args] if isinstance(args, (list, tuple)) else [str(args)])
                super().__init__(args, *a, **kw)

        _InspectedWorkspace.leaks = []
        with tempfile.TemporaryDirectory() as scratch, mock.patch("subprocess.Popen", RecordingPopen):
            os.chmod(scratch, 0o700)
            executor.execute_claimed_job(
                client,
                claim_info={"claim_id": "claim-m7h2-secrets-1", "job_digest": "d" * 64, "plan": plan},
                machine_id="machine-m7h2",
                scope_id="scope-m7h2-1",
                scratch_root=scratch,
                workspace_factory=_InspectedWorkspace,
            )

        ends = [payload for kind, payload in client.observed if kind == "step_end"]
        self.assertEqual([e["exit_code"] for e in ends], [0, 0, 3], ends)
        # The directory comes from the rendered template, and the failure is allowed by a secret.
        self.assertIn("/workspace/***", ends[2]["log"])
        self.assertTrue(ends[2]["continue_on_error"])
        self.assertEqual(ends[0]["outputs"]["_annotations"][0]["file"], "***")
        log = ends[0]["log"]
        self.assertIn("val=***", log)
        self.assertIn("lower=***", log)
        self.assertIn("job=***", log)
        self.assertIn("gh=***", log)
        self.assertIn("missing=[]", log)
        self.assertIn("multi=***", log)
        self.assertIn("checked", ends[1]["log"])
        self.assertEqual(
            {k: v for k, v in ends[0]["outputs"].items() if k != "_annotations"}, {"plain": "ok"}
        )
        self.assertEqual(len(ends[0]["outputs"]["_annotations"]), 1)
        complete = [payload for kind, payload in client.observed if kind == "complete"]
        self.assertEqual(complete[0]["job_outputs"], {"ok": "fine"})

        everything = json.dumps(client.observed)
        for value in (SINGLE, "multi-Secret-7Q", "second-line-9Z", TOKEN, DIRNAME):
            self.assertNotIn(value, everything)
            for argv in launched:
                self.assertFalse(any(value in arg for arg in argv), f"{value!r} in argv {argv[:4]}")
        self.assertTrue(any("--args" in argv for argv in launched))
        self.assertEqual(_InspectedWorkspace.leaks, [])

    def test_composite_actions_do_not_see_the_secrets_context(self):
        comp_ctx = executor.composite_context(_ctx(), {"x": "in"})
        self.assertEqual(executor.interpolate_template("[${{ inputs.x }}]", comp_ctx), "[in]")
        with self.assertRaises(executor.StepExpressionError):
            executor.interpolate_template("${{ secrets.SINGLE }}", comp_ctx)
