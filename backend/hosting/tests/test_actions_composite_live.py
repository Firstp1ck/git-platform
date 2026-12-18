"""Exercise nested action authorization against a real checkout and the Linux supervisor."""

from pathlib import Path

from . import test_actions_m2 as m2
from .base import git
from .test_reviews import key

WORKFLOW = """name: Nested actions
on:
  workflow_dispatch:
    inputs:
      scenario:
        type: string
        required: true
permissions:
  contents: read
jobs:
  nested:
    runs-on: ubuntu-latest
    steps:
      - id: checkout
        run: |
          export GIT_CONFIG_COUNT=1
          export GIT_CONFIG_KEY_0="http.$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git/.extraHeader"
          export GIT_CONFIG_VALUE_0="Authorization: Bearer $GITHUB_TOKEN"
          git clone --no-tags --no-checkout "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git" .
          git checkout -q --detach "$GITHUB_SHA"
      - id: change
        if: inputs.scenario == 'changed'
        run: echo '// changed after approval' >> .github/actions/leaf/main.js
      - id: invoke
        uses: ./.github/actions/outer
        with:
          scenario: ${{ inputs.scenario }}
      - id: observe
        run: echo "output=${{ steps.invoke.outputs.value }}" >> trace
"""

OUTER = """name: Outer
description: Invoke another local composite
inputs:
  scenario:
    description: Test case
    required: true
outputs:
  value:
    description: Child result
    value: ${{ steps.inner.outputs.answer }}
runs:
  using: composite
  steps:
    - id: inner
      uses: ./.github/actions/inner # reviewed child
      with:
        mode: ${{ inputs.scenario }}
"""

INNER = """name: Inner
description: Use the same action twice
inputs:
  mode:
    description: Test case
    required: true
outputs:
  answer:
    description: Second result
    value: ${{ steps.two.outputs.result }}
runs:
  using: composite
  steps:
    - id: one
      uses: './.github/actions/leaf' # first invocation
      with:
        label: first
    - id: edit
      if: inputs.mode == 'between'
      shell: bash
      run: echo '// changed before the second call' >> .github/actions/leaf/main.js
    - id: two
      uses: ./.github/actions/leaf
      env:
        FROM_EXPR: ${{ env.NESTED_SETUP }}
      with:
        label: ${{ steps.one.outputs.result }}-${{ inputs.mode }}
"""

LEAF = """name: Leaf
description: Write an independent record of main and post
inputs:
  label:
    description: Invocation name
    required: true
outputs:
  result:
    description: Labeled result
runs:
  using: node24
  main: main.js
  post: post.js
"""

MAIN = r"""
const fs = require("node:fs");
const label = process.env.INPUT_LABEL;
if (label === "first") {
  fs.appendFileSync(process.env.GITHUB_ENV, "NESTED_SETUP=ready\n");
  fs.appendFileSync(process.env.GITHUB_PATH, "/workspace/nested-bin\n");
} else if (process.env.FROM_EXPR !== "ready" || process.env.NESTED_SETUP !== "ready" ||
           !process.env.PATH.startsWith("/workspace/nested-bin:")) {
  process.exit(4);
}
fs.appendFileSync("trace", "main=" + label + "\n");
fs.appendFileSync(process.env.GITHUB_OUTPUT, "result=" + label + "-ok\n");
fs.appendFileSync(process.env.GITHUB_STATE, "saved=" + label + "\n");
console.log("::save-state name=other::" + label);
if (label.endsWith("-fail")) process.exitCode = 3;
"""

POST = r"""
const { STATE_saved, STATE_other } = process.env;
require("node:fs").appendFileSync("trace", "post=" + STATE_saved + "/" + STATE_other + "\n");
"""


class CompositeLiveTests(m2.ActionsM2EndToEndLinuxSupervisorTests):
    test_real_linux_supervisor_end_to_end_and_fresh_rerun_workspace = None

    def _manage(self, *args, **kwargs):
        if args[0] == "enroll_actions_pool":
            args = (*args, "--egress-policy", "gateway_only")
        return super()._manage(*args, **kwargs)

    def write(self, endpoint, **body):
        code, result = self._post(self.actions_url + endpoint, dict(request_id=key(), **body))
        self.assertEqual(code, 200, result.get("code"))
        return result

    def run_case(self, scenario):
        from workers.actions import confinement, executor

        run = self.write(f"/{self.policy}/dispatch", ref=self.pin, inputs={"scenario": scenario})
        scope = "nested-" + scenario
        job = self.client.poll(
            machine_id="host-e2e",
            scope_id=scope,
            image_digest=self.measured_digest,
            protocol_version=1,
            enforcement=self.enforcement,
        )["job"]
        self.assertIsNotNone(job)
        trace = []
        entries = []

        class Observer(confinement.IsolatedJobWorkspace):
            def run_shell_step(self, **kwargs):
                if argv := kwargs.get("argv"):
                    entries.append(Path(argv[-1]).name)
                return super().run_shell_step(**kwargs)

            def teardown(self, **kwargs):
                try:
                    trace.append(self.read_workspace_file("trace"))
                finally:
                    proof = super().teardown(**kwargs)
                return proof

        executor.execute_claimed_job(
            self.client,
            claim_info=job,
            machine_id="host-e2e",
            scope_id=scope,
            scratch_root=self.scratch,
            workspace_factory=Observer,
        )
        self.assertEqual(list(self.scratch.iterdir()), [])
        url = self.actions_url + f"/runs/{run['id']}"
        code, detail = self._get(url)
        self.assertEqual(code, 200)
        result = detail["latest_attempt"]["jobs"][0]
        self.assertTrue(result["cleanup_verified"])
        code, logs = self._get(url + "/logs")
        self.assertEqual(code, 200)
        log = "".join(chunk["content"] for chunk in logs["chunks"])
        self.assertNotIn("gpact_", log)
        return detail["status"], result["steps"], entries, trace, log

    def test_repeated_leaf_state_and_checkout_integrity(self):
        from workers.actions import confinement
        from workers.actions.client import SupervisorClient

        path = ".github/workflows/nested.yml"
        work = self.root / "consumer"
        git(self.root, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "consumer")
        for name, data in {
            path: WORKFLOW,
            ".github/actions/outer/action.yml": OUTER,
            ".github/actions/inner/action.yml": INNER,
            ".github/actions/leaf/action.yml": LEAF,
            ".github/actions/leaf/main.js": MAIN,
            ".github/actions/leaf/post.js": POST,
        }.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(data)
        git(work, "add", "-A")
        git(work, "commit", "-m", "pin nested actions")
        git(work, "push", "origin", "HEAD:main")
        self.pin = git(work, "rev-parse", "HEAD")
        self.policy = self.write("/approve", path=path, ref=self.pin, version="0")["id"]
        self.client = SupervisorClient(self.origin, self.sup_token)
        self.enforcement = confinement.probe_enforcement(
            vcpus=2, memory_mib=4096, pids_max=512, scratch_mib=16384, require_network_deny=True
        )
        status, steps, entries, trace, log = self.run_case("pass")
        self.assertEqual(status, "succeeded", log[-420:])
        self.assertEqual(entries, ["main.js", "main.js", "post.js", "post.js"])
        self.assertEqual(
            trace,
            [
                "main=first\nmain=first-ok-pass\noutput=first-ok-pass-ok\n"
                "post=first-ok-pass/first-ok-pass\npost=first/first\n"
            ],
        )
        self.assertEqual(steps[2]["outputs"], {"value": "first-ok-pass-ok"})
        self.assertEqual([s["phase"] for s in steps], ["main"] * 4 + ["post"] * 2)

        status, steps, entries, trace, log = self.run_case("fail")
        self.assertEqual(status, "failed")
        self.assertEqual(entries, ["main.js", "main.js", "post.js", "post.js"])
        self.assertEqual(
            trace,
            [
                "main=first\nmain=first-ok-fail\npost=first-ok-fail/first-ok-fail\npost=first/first\n"
            ],
        )
        self.assertEqual(steps[2]["exit_code"], 3)
        self.assertEqual(steps[3]["conclusion"], "skipped")

        status, steps, entries, trace, log = self.run_case("changed")
        self.assertEqual(status, "failed")
        self.assertEqual(steps[1]["conclusion"], "success")
        self.assertEqual(steps[2]["conclusion"], "failure")
        self.assertEqual(entries, [])
        self.assertEqual(trace, [None])
        self.assertIn("actions_local_modified_after_checkout", log)

        status, steps, entries, trace, log = self.run_case("between")
        self.assertEqual(status, "failed")
        self.assertEqual(steps[2]["conclusion"], "failure")
        self.assertEqual(entries, ["main.js", "post.js"])
        self.assertEqual(trace, ["main=first\npost=first/first\n"])
        self.assertIn("actions_local_modified_after_checkout", log)
