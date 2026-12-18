import copy
import json
import tempfile
import uuid

from test_gp import FIXTURES, REPOS, TOKEN, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
NATIVE = json.loads((FIXTURES / "runs.json").read_text())
ACTIONS = REPOS + "/7/actions"
MANIFEST = ["actions", "manifest"]
LIST = ["actions", "workflow", "list", "7"]
SHOW = ["actions", "workflow", "show", "7", "12"]
HISTORY = ["actions", "workflow", "history", "7", "12"]
REQUIRED = ["actions", "workflow", "requirements", "7", "--branch", "main"]
REPO_READS = (LIST, SHOW, HISTORY, REQUIRED)


def changed(key, **fields):
    reply = copy.deepcopy(EXAMPLES[key])
    reply.update(fields)
    return reply


class ActionsPolicyReads(LoopbackCase):
    def test_reads_use_exact_get_routes_and_match_shared_examples(self):
        for args, path, query, key, label in (
            (
                MANIFEST,
                "/api/v1/actions/manifest",
                {},
                "manifest",
                "Execution on this installation disabled",
            ),
            (
                LIST,
                ACTIONS,
                {},
                "policies",
                "Policy 12  .github/workflows/ci.yml  version 2  enabled",
            ),
            (SHOW, ACTIONS + "/12", {}, "policy", "Approval fingerprint " + "f" * 64),
            (
                HISTORY,
                ACTIONS + "/12/history",
                {},
                "history",
                "Policy 9  .github/workflows/ci.yml  version 1",
            ),
            (
                REQUIRED,
                ACTIONS + "/required_jobs",
                {"branch": ["main"]},
                "requirements",
                "  .github/workflows/ci.yml  lint",
            ),
        ):
            with self.subTest(args=args):
                reply = EXAMPLES[key]
                result = self.invoke(args, reply)
                self.assertIn(label, result.stdout)
                self.assertEqual(result.stderr, "")
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("GET", path, query, None))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)

    def test_manifest_is_public_and_repository_reads_are_not(self):
        result = self.invoke(["--anonymous", *MANIFEST], EXAMPLES["manifest"])
        self.assertNotIn("Authorization", self.server.calls[0][3])
        self.assertIn("actions/checkout@11d5960a326750d5838078e36cf38b85af677262", result.stdout)
        for args in REPO_READS:
            with self.subTest(args=args):
                refused = self.invoke(["--anonymous", *args], exit_code=2)
                self.assertIn("--anonymous is only available for public reads", refused.stderr)

    def test_manifest_keeps_execution_switch_pins_and_support_apart(self):
        out = self.invoke(MANIFEST, EXAMPLES["manifest"]).stdout
        self.assertIn("Reviewed action pins (approved sources; status is execution support)", out)
        self.assertIn("commit ea165f8d65b6e75b540449e92b4886f43607fa02  MIT  unsupported", out)
        self.assertIn("runners.windows_and_macos  unsupported  platforms  M9", out)
        self.assertIn("Worker gp-worker (rust, MIT)  status m0_verified_disabled_in_m1", out)
        enabled = self.invoke(MANIFEST, changed("manifest", execution_enabled=True)).stdout
        self.assertIn("Execution on this installation enabled", enabled)
        self.assertIn("  unsupported", enabled)
        long = changed("manifest")
        long["capabilities"][0]["conditions"] = "word " * 1000
        out = self.invoke(MANIFEST, long).stdout
        self.assertTrue(all(len(line) < 400 for line in out.splitlines()))
        self.assertIn("\u2026", out)
        self.assertIn("gp --json actions manifest", out)
        self.assertEqual(json.loads(self.invoke(MANIFEST, long, machine=True).stdout), long)

    def test_enabled_policy_is_never_reported_as_runnable(self):
        out = self.invoke(SHOW, EXAMPLES["policy"]).stdout
        self.assertIn("An enabled policy records approval only.", out)
        self.assertNotIn("can run", out.replace("worker can run", ""))
        self.assertIn(f"commit {'4' * 40}", out)
        self.assertIn(
            "remote_action  actions/upload-artifact@v4  commit ea165f8d65b6e75b540449e92b4886f43607fa02",
            out,
        )
        self.assertIn("content digest not recorded", out)
        self.assertIn("local_action  ./.github/actions/greet/action.yml", out)
        self.assertIn("Triggers pull_request, push, workflow_dispatch", out)
        disabled = self.invoke(SHOW, changed("policy", enabled=False)).stdout
        self.assertIn("version 2  disabled", disabled)
        self.invoke(SHOW, changed("policy", executable=True), exit_code=3)

    def test_valid_empty_results_are_explicit(self):
        self.assertEqual(
            self.invoke(LIST, EXAMPLES["policies_empty"]).stdout,
            "No approved Actions workflow policies.\n",
        )
        out = self.invoke(REQUIRED, EXAMPLES["requirements_empty"]).stdout
        self.assertIn("Branch main  version 1  no queue checks", out)
        self.assertIn("No required Actions jobs.", out)
        self.assertEqual(self.invoke(HISTORY, dict(items=[], next=None)).stdout, "No revisions.\n")
        queue = self.invoke(REQUIRED, changed("requirements", queue=True)).stdout
        self.assertIn("queue checks required", queue)
        self.invoke(REQUIRED, changed("requirements_empty", queue=True), exit_code=3)

    def test_history_paging_sends_cursor_and_prints_next_hint(self):
        newer = changed("policy", id=40, version=5)
        older = changed("policy", id=31, version=4)
        reply = dict(items=[newer, older], next=31)
        out = self.invoke([*HISTORY, "--before", "41"], reply).stdout
        self.assertEqual(self.server.calls[0][2], {"before": ["41"]})
        self.assertIn("Next page: gp actions workflow history 7 12 --before 31", out)
        for bad in (
            dict(reply, next=40),
            dict(items=[older, newer], next=None),
            dict(items=[newer, changed("policy", id=31, version=5)], next=None),
            dict(
                items=[newer, changed("policy", id=31, version=4, path=".github/workflows/b.yml")],
                next=None,
            ),
        ):
            with self.subTest(bad=bad["next"]):
                self.invoke(HISTORY, bad, exit_code=3)
        self.invoke([*HISTORY, "--before", "40"], reply, exit_code=3)
        for value in ("0", "-1", "x", "1.5"):
            self.invoke([*HISTORY, "--before", value], exit_code=2)

    def test_branch_query_is_url_encoded_and_identity_checked(self):
        branch = "topic/é&x+y#one"
        reply = changed("requirements", branch=branch)
        out = self.invoke([*REQUIRED[:4], "--branch", branch], reply).stdout
        self.assertEqual(self.server.calls[0][2], {"branch": [branch]})
        self.assertIn(f"Branch {branch}  version 3", out)
        self.invoke(REQUIRED, reply, exit_code=3)
        for value in ("", "bad..name", "a b", "x" * 256):
            self.invoke([*REQUIRED[:4], "--branch", value], exit_code=2)
        self.invoke(REQUIRED[:4], exit_code=2)

    def test_wrong_identifiers_types_shapes_and_versions_are_rejected(self):
        policy = EXAMPLES["policy"]
        pins = policy["pins"]
        cases = [
            (SHOW, changed("policy", id=13)),
            (SHOW, changed("policy", id="12")),
            (SHOW, changed("policy", version=0)),
            (SHOW, changed("policy", version="2")),
            (SHOW, changed("policy", enabled="true")),
            (SHOW, changed("policy", source_commit="4" * 39)),
            (SHOW, changed("policy", approval_fingerprint="F" * 64)),
            (SHOW, changed("policy", path="ci.yml")),
            (SHOW, changed("policy", created_at="2026-12-17T10:05:00+01:00")),
            (SHOW, changed("policy", files=[])),
            (SHOW, changed("policy", files=[dict(policy["files"][0], tree_oid="bad")])),
            (SHOW, changed("policy", triggers=["push", "push"])),
            (SHOW, changed("policy", extra=True)),
            (SHOW, {k: v for k, v in policy.items() if k != "pins"}),
            (SHOW, changed("policy", pins=[pins[1], pins[0]])),
            (SHOW, changed("policy", pins=[dict(pins[1], resolved_ref="v4")])),
            (SHOW, changed("policy", pins=[dict(pins[1], source_authority="repository")])),
            (SHOW, changed("policy", pins=[dict(pins[0], content_sha256="")])),
            (SHOW, changed("policy", pins=[dict(pins[0], kind="unknown", source_authority=None)])),
            (SHOW, changed("policy", pins=[dict(pins[0], resolved_ref="different.yml")])),
            (LIST, {"items": [policy]}),
            (LIST, {"items": EXAMPLES["policies"]["items"] * 2}),
            (LIST, {"items": [], "next": None}),
            (HISTORY, EXAMPLES["policies"]),
            (MANIFEST, changed("manifest", schema_version=2)),
            (MANIFEST, changed("manifest", schema_version=True)),
            (MANIFEST, changed("manifest", schema="other")),
            (MANIFEST, changed("manifest", execution_enabled=1)),
            (MANIFEST, changed("manifest", capabilities=EXAMPLES["manifest"]["capabilities"] * 2)),
            (REQUIRED, changed("requirements", version="3")),
            (REQUIRED, changed("requirements", version=-1)),
            (
                REQUIRED,
                changed("requirements", jobs=list(reversed(EXAMPLES["requirements"]["jobs"]))),
            ),
            (
                REQUIRED,
                changed("requirements", jobs=[{"path": ".github/workflows/ci.yml", "job": "1bad"}]),
            ),
            (REQUIRED, changed("requirements", workflows=[])),
            (REQUIRED, []),
        ]
        for args, reply in cases:
            with self.subTest(args=args, reply=str(reply)[:80]):
                result = self.invoke(args, reply, exit_code=3)
                self.assertIn("invalid_response", result.stderr)
        self.invoke(SHOW, b"not json", exit_code=3)
        for args in (
            ["actions", "workflow", "show", "7", "0"],
            ["actions", "workflow", "show", "x", "12"],
            ["actions", "workflow", "show", "7"],
            ["actions", "workflow", "list"],
            ["actions", "manifest", "7"],
            ["actions", "workflow", "validate", "7"],
            ["actions", "workflow", "disable", "7"],
            ["actions"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)

    def test_unknown_pin_kind_with_null_authority_never_reaches_output(self):
        policy = changed("policy")
        policy["pins"][0].update(kind="\x1b[2J", source_authority=None)
        for args, reply in ((SHOW, policy), (HISTORY, dict(items=[policy], next=None))):
            for machine in (False, True):
                with self.subTest(args=args, machine=machine):
                    result = self.invoke(args, reply, machine=machine, exit_code=3)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("invalid_response", result.stderr)
                    self.assertNotIn("\x1b", result.stderr)

    def test_old_servers_and_removed_access_use_global_errors(self):
        missing = EXAMPLES["not_found"]
        for args in (MANIFEST, LIST, REQUIRED):
            with self.subTest(args=args):
                result = self.invoke(args, missing, status=404, exit_code=1)
                self.assertIn("may not support Actions policies", result.stderr)
                machine = self.invoke(args, missing, status=404, machine=True, exit_code=1)
                self.assertEqual(json.loads(machine.stderr), dict(missing, status=404))
        result = self.invoke(SHOW, missing, status=404, exit_code=1)
        self.assertIn("Check the policy ID with gp actions workflow list 7.", result.stderr)
        self.assertNotIn("may not support", result.stderr)
        repo_gone = dict(code="repository_not_found", detail="Repository not found.")
        self.assertNotIn(
            "may not support", self.invoke(LIST, repo_gone, status=404, exit_code=1).stderr
        )
        denied = self.invoke(REQUIRED, EXAMPLES["forbidden"], status=403, exit_code=1).stderr
        self.assertIn("forbidden", denied)
        self.assertIn("needs repository administration", denied)
        self.assertIn("gp repo show 7", denied)
        revoked = dict(code="invalid_credentials", detail="Sign in again.")
        self.assertIn(
            "invalid_credentials", self.invoke(HISTORY, revoked, status=401, exit_code=1).stderr
        )
        self.assertIn("http_error", self.invoke(LIST, b"<html>", status=500, exit_code=1).stderr)
        self.assertIn("redirect", self.invoke(LIST, {}, status=302, exit_code=1).stderr)

    def test_unsafe_terminal_text_is_inert(self):
        evil = "\x1b[2J\r\u009b\u202e\u2028"
        policy = changed(
            "policy", path=f".github/workflows/ci{evil}.yml", runner_pools=[f"pool{evil}"]
        )
        local = f".github/actions/{evil}/action.yml"
        policy["pins"][0].update(requested_ref=f"./{local}", resolved_ref=local, call_path=local)
        manifest = changed("manifest", manifest_version=f"m{evil}")
        manifest["capabilities"][0]["conditions"] = f"cond{evil}"
        manifest["reviewed_action_pins"][0]["tag"] = f"v{evil}"
        requirements = changed("requirements", branch="topic/\u200bhidden")
        for args, reply in (
            (SHOW, policy),
            (HISTORY, dict(items=[policy], next=None)),
            (LIST, {"items": [{k: v for k, v in policy.items() if k != "pins"}]}),
            (MANIFEST, manifest),
            ([*REQUIRED[:4], "--branch", "topic/\u200bhidden"], requirements),
        ):
            with self.subTest(args=args):
                out = self.invoke(args, reply).stdout
                self.assertTrue(all(c.isprintable() or c == "\n" for c in out), out)
                self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)
        self.assertIn(r"ci\x1b[2J\r\x9b\u202e\u2028.yml", self.invoke(SHOW, policy).stdout)

    def test_native_workflow_commands_are_unchanged(self):
        automation = REPOS + "/7/automation"
        for args, path, key in (
            (["workflow", "list", "7"], automation + "/workflows", "workflows"),
            (["workflow", "show", "7", "8"], automation + "/workflows/8", "workflow"),
            (
                ["workflow", "requirements", "7", "--branch", "main"],
                automation + "/requirements",
                "requirements",
            ),
            (["run", "show", "7", "51"], automation + "/runs/51", "run"),
        ):
            with self.subTest(args=args):
                self.invoke(args, NATIVE[key])
                self.assertEqual(self.server.calls[0][1], path)
        # Each family refuses the other's responses instead of falling back.
        self.invoke(["workflow", "list", "7"], EXAMPLES["policies"], exit_code=3)
        self.invoke(LIST, NATIVE["workflows"], exit_code=3)
        self.invoke(SHOW, NATIVE["workflow"], exit_code=3)


CI = ".github/workflows/ci.yml"
NEW = "5" * 40
INVALID = "6" * 40
VALIDATE = ["actions", "workflow", "validate", "7"]
APPROVE = ["actions", "workflow", "approve", "7", CI, "--oid", NEW, "--version", "2"]
DISABLE = ["actions", "workflow", "disable", "7", "12"]
REQUEST = "0b5b3a5e-7f3c-4c39-9d43-5a1f3b0b9e21"


def preview_args(key, ref=None):
    reply = EXAMPLES[key]
    return [*VALIDATE, reply["path"], "--ref", ref or reply["source_commit"]], reply


def runner_reply(runs_on, pools):
    """An unsupported report for a runner selection that maps to no local pool."""
    reply = changed("preview_unsupported", runner_pools=pools)
    reply["jobs"] = [dict(reply["jobs"][0], id="build", runs_on=runs_on)]
    reply["diagnostics"] = [
        {
            "file": reply["path"],
            "line": 7,
            "column": 14,
            "path": "jobs.build.runs-on",
            "key": "runs-on",
            "kind": "unsupported",
            "code": "runner-label",
            "reason": "runner selection has no mapped local pool",
            "capability": "runner.label",
        }
    ]
    return reply


class ActionsPolicyValidation(LoopbackCase):
    def test_approval_hint_keeps_the_account_that_requested_validation(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {"HOME": home, "GIT_PLATFORM_TOKEN_WORK": TOKEN}
        identity = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
        self.invoke(
            ["account", "add", "WORK", "--user", identity["user"], "--origin", self.origin],
            identity,
            **env,
        )
        args, reply = preview_args("preview")
        result = self.invoke(
            ["--account", "WORK", *args], identity, followups=[(200, reply)], calls=2, **env
        )
        self.assertIn(
            f"gp --account WORK actions workflow approve 7 {CI} --oid {NEW}", result.stdout
        )

    def test_validate_is_a_receiptless_post_of_path_and_ref(self):
        for key, ref, label in (
            ("preview", None, "Status VALID  .github/workflows/ci.yml"),
            ("preview_initial", "main", "Current policy none  approve as initial version 0"),
            ("preview_invalid", "refs/heads/main", "Status INVALID  .github/workflows/node.yml"),
            ("preview_unsupported", None, "Status UNSUPPORTED  .github/workflows/svc.yml"),
        ):
            with self.subTest(key=key):
                args, reply = preview_args(key, ref)
                result = self.invoke(args, reply)
                self.assertIn(label, result.stdout)
                self.assertEqual(result.stderr, "")
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params), ("POST", ACTIONS + "/validate", {}))
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(body, {"path": reply["path"], "ref": args[-1]})
                machine = self.invoke(args, reply, machine=True)
                self.assertEqual(json.loads(machine.stdout), reply)
                self.assertEqual(machine.stderr, "")

    def test_preview_shows_identity_changes_pins_and_next_step(self):
        out = self.invoke(preview_args("preview")[0], EXAMPLES["preview"]).stdout
        for part in (
            f"Commit {NEW}  from {NEW}",
            "Approval fingerprint " + EXAMPLES["preview"]["approval_fingerprint"],
            f"Current policy 12  version 2  enabled  commit {'4' * 40}  approval does not match",
            "Max permissions contents: read",
            "  .github/workflows/ci.yml  build  runs-on ubuntu-latest",
            "  local_action  .github/actions/greet/action.yml  sha256 ",
            "  tree 2dc1d35165520f10db77e61a24bd69725c337088",
            "  actions/upload-artifact@v4  commit ea165f8d65b6e75b540449e92b4886f43607fa02"
            "  content digest not recorded",
            "Changes against current policy\n  files modified  .github/actions/greet/action.yml",
            "Diagnostics none",
            f"To approve: gp actions workflow approve 7 .github/workflows/ci.yml --oid {NEW}"
            " --version 2",
            "Validation approves nothing.",
        ):
            self.assertIn(part, out)
        initial = self.invoke(preview_args("preview_initial")[0], EXAMPLES["preview_initial"])
        self.assertIn(f"--oid {NEW} --version 0", initial.stdout)
        self.assertIn(
            "files added  .github/actions/greet/action.yml, .github/workflows/ci.yml",
            initial.stdout,
        )
        matched = copy.deepcopy(EXAMPLES["preview"])
        matched["current_policy"]["approval_fingerprint"] = matched["approval_fingerprint"]
        matched["current_policy"]["matches_active_approval"] = True
        out = self.invoke(preview_args("preview")[0], matched).stdout
        self.assertIn("approval matches this report", out)
        self.assertIn("already approves this fingerprint", out)
        self.assertNotIn("To approve", out)
        for key, diagnostic in (
            (
                "preview_invalid",
                "  local/action.yml:5:9  invalid  action_entry_escape  key main"
                "  runs.main must stay inside the local action directory  (actions.local-reference)",
            ),
            (
                "preview_unsupported",
                "  .github/workflows/svc.yml:12:5  unsupported  job-key  key services",
            ),
        ):
            with self.subTest(key=key):
                out = self.invoke(*preview_args(key)).stdout
                self.assertIn(diagnostic, out)
                self.assertIn("Approval is refused while the status is", out)
                self.assertNotIn("To approve", out)

    def test_validate_never_announces_receipts_or_uncertain_outcomes(self):
        args, reply = preview_args("preview")
        for status, exit_code in ((None, 3), (503, 1), (500, 1), (201, 3), (200, 3)):
            with self.subTest(status=status):
                error = self.invoke(args, {}, status=status, exit_code=exit_code, machine=True)
                self.assertNotIn("request_id", json.loads(error.stderr))
                self.assertNotIn("Outcome unknown", error.stderr)
        self.invoke([*args, "--request-id", REQUEST], exit_code=2)
        missing = self.invoke(args, EXAMPLES["workflow_not_found"], status=404, exit_code=1)
        self.assertIn("workflow_not_found", missing.stderr)
        self.assertNotIn("may not support", missing.stderr)
        old = self.invoke(args, EXAMPLES["not_found"], status=404, exit_code=1)
        self.assertIn("may not support Actions policies", old.stderr)
        denied = self.invoke(args, EXAMPLES["forbidden"], status=403, exit_code=1)
        self.assertIn("Validating needs repository administration.", denied.stderr)

    def test_validate_arguments_follow_server_rules(self):
        reply = EXAMPLES["preview"]
        for path in (
            "ci.yml",
            ".github/workflows/ci.txt",
            ".github/workflows/a/b.yml",
            ".github/workflows/$x.yml",
            ".github/workflows/" + "é" * 120 + ".yml",
        ):
            with self.subTest(path=path):
                self.invoke([*VALIDATE, path, "--ref", "main"], exit_code=2)
        for ref in ("", "a b", "bad..name", "x\ny", "main.lock/x", "a" * 256):
            with self.subTest(ref=ref):
                self.invoke([*VALIDATE, CI, "--ref", ref], exit_code=2)
        self.invoke([*VALIDATE, CI], exit_code=2)
        self.invoke(["--anonymous", *VALIDATE, CI, "--ref", "main"], exit_code=2)
        topic = "topic/é&x"
        self.invoke([*VALIDATE, CI, "--ref", topic], reply)
        self.assertEqual(self.server.calls[0][-1]["ref"], topic)

    def test_preview_identity_shape_and_consistency_are_checked(self):
        preview = EXAMPLES["preview"]
        args = preview_args("preview")[0]
        invalid = EXAMPLES["preview_invalid"]
        bad_current = copy.deepcopy(preview)
        bad_current["current_policy"]["matches_active_approval"] = True
        disabled_match = copy.deepcopy(preview)
        disabled_match["current_policy"].update(
            enabled=False, approval_fingerprint=preview["approval_fingerprint"]
        )
        disabled_match["current_policy"]["matches_active_approval"] = True
        cases = [
            (args, changed("preview", path=".github/workflows/other.yml")),
            (args, changed("preview", source_commit="7" * 40)),
            (args, changed("preview", status="invalid")),
            (args, changed("preview", status="pending")),
            (args, changed("preview", executable=True)),
            (args, changed("preview", version=2)),
            (args, changed("preview", version=True)),
            (args, changed("preview", root_sha256="")),
            (args, changed("preview", files=[])),
            (args, changed("preview", extra=1)),
            (args, {k: v for k, v in preview.items() if k != "changed_pins"}),
            (args, changed("preview", pins=preview["pins"] * 2)),
            (args, changed("preview", pins=[dict(preview["pins"][0], commit="v4")])),
            (args, changed("preview", jobs=[dict(preview["jobs"][0], runs_on=7)])),
            (args, changed("preview", jobs=[dict(preview["jobs"][0], steps=[])])),
            (args, changed("preview", local_dependencies=[None])),
            (args, changed("preview", local_dependencies=["action"])),
            (args, changed("preview", local_dependencies=[[]])),
            (
                args,
                changed(
                    "preview", local_dependencies=[dict(preview["local_dependencies"][0], kind="x")]
                ),
            ),
            (args, changed("preview", changed_pins={"files_added": []})),
            (args, changed("preview", diagnostics=invalid["diagnostics"])),
            (args, changed("preview", current_policy=dict(preview["current_policy"], id="12"))),
            (args, bad_current),
            (args, disabled_match),
            (
                preview_args("preview_invalid")[0],
                changed(
                    "preview_invalid", diagnostics=[dict(invalid["diagnostics"][0], kind="warning")]
                ),
            ),
            (preview_args("preview_invalid")[0], changed("preview_invalid", diagnostics=[])),
            (
                preview_args("preview_unsupported")[0],
                changed("preview_unsupported", status="invalid"),
            ),
            (args, []),
        ]
        for argv, reply in cases:
            with self.subTest(reply=str(reply)[:120]):
                for machine in (False, True):
                    result = self.invoke(argv, reply, machine=machine, exit_code=3)
                    self.assertIn("invalid_response", result.stderr)
                    self.assertNotIn("Outcome unknown", result.stderr)

    def test_unsupported_preview_keeps_duplicate_runner_labels(self):
        args, example = preview_args("preview_unsupported")
        data = copy.deepcopy(example)
        data["jobs"][0]["runs_on"] = ["self-hosted", "self-hosted"]
        data["runner_pools"] = ["self-hosted"]
        human = self.invoke(args, data)
        self.assertIn("Status UNSUPPORTED", human.stdout)
        self.assertIn("runs-on self-hosted, self-hosted", human.stdout)
        self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)

    def test_unmapped_runner_selections_keep_their_diagnostics(self):
        """The shapes the Node validator returned for selections that map to no local pool."""
        argv = preview_args("preview_unsupported")[0]
        wide = "a" * 256
        unique = [f"pool{n}" for n in range(65)]
        cases = [
            ("repeat", ["ubuntu-latest"] * 65, ["ubuntu-latest"], "runs-on ubuntu-latest, "),
            ("unique", unique, sorted(unique), "runs-on pool0, pool1, pool2, "),
            ("wide", wide, [wide], f"runs-on {wide}\n"),
            ("blank", " ", [" "], 'runs-on " "\n'),
            ("padded", ["linux", " gpu\t"], [" gpu\t", "linux"], 'runs-on linux, " gpu\\t"\n'),
            ("ordinary", ["self-hosted", "linux"], ["linux", "self-hosted"], "self-hosted, linux"),
        ]
        for name, labels, pools, shown in cases:
            with self.subTest(name):
                reply = runner_reply(labels, pools)
                out = self.invoke(argv, reply).stdout
                self.assertIn("Status UNSUPPORTED", out)
                self.assertIn(shown, out)
                self.assertIn("  .github/workflows/svc.yml:7:14  unsupported  runner-label", out)
                self.assertIn("Approval is refused while the status is unsupported.", out)
                self.assertNotIn("To approve", out)
                self.assertTrue(all(c.isprintable() or c == "\n" for c in out), out)
                self.assertEqual(json.loads(self.invoke(argv, reply, machine=True).stdout), reply)
        out = self.invoke(argv, runner_reply(["ubuntu-latest"] * 65, ["ubuntu-latest"])).stdout
        self.assertIn("runs-on " + ", ".join(["ubuntu-latest"] * 65) + "\n", out)
        out = self.invoke(argv, runner_reply(unique, sorted(unique))).stdout
        self.assertIn("runs-on " + ", ".join(unique) + "\n", out)
        self.assertIn("Runner pools " + ", ".join(sorted(unique)) + "\n", out)
        out = self.invoke(argv, runner_reply(" ", [" "])).stdout
        self.assertIn('Runner pools " "\n', out)

    def test_runner_labels_within_the_validator_output_bound_are_accepted(self):
        argv = preview_args("preview_unsupported")[0]
        largest = "a" * (1024 * 1024)
        many = ["a"] * (1024 * 1024 // 4)
        evil = "\x1b[2J\r\u009b\u202e\u2028"
        cases = [
            (largest, [largest], "a" * 255 + "\u2026\n"),
            (many, ["a"], "a, a and 262016 more; see gp --json\n"),
            ([" " + evil], [" " + evil], r'runs-on " \u001b[2J\r\x9b\u202e\u2028"'),
        ]
        for labels, pools, shown in cases:
            with self.subTest(shown):
                reply = runner_reply(labels, pools)
                out = self.invoke(argv, reply).stdout
                self.assertIn(shown, out)
                self.assertTrue(all(c.isprintable() or c == "\n" for c in out))
                self.assertTrue(all(len(line) < 4000 for line in out.splitlines()))
                self.assertEqual(json.loads(self.invoke(argv, reply, machine=True).stdout), reply)

    def test_malformed_runner_selections_are_rejected(self):
        argv = preview_args("preview_unsupported")[0]
        over = "\u00e9" * (1024 * 1024 // 2 + 1)
        cases = [
            ("", [""]),
            ([""], [""]),
            (["linux", ""], ["linux"]),
            ([], []),
            (7, []),
            ([7], []),
            ([None], []),
            ({"group": "x"}, []),
            ("a\0b", ["a\0b"]),
            (["a\0b"], ["a\0b"]),
            ("\ud800", ["\ud800"]),
            (["x\udc00"], ["x\udc00"]),
            ("a" * (1024 * 1024 + 1), ["a"]),
            (over, ["a"]),
            (["a"] * (1024 * 1024 // 4 + 1), ["a"]),
            ("linux", ["linux", "linux"]),
            ("linux", [""]),
            ("linux", [7]),
            ("linux", "linux"),
            ("linux", ["a"] * (1024 * 1024 // 4 + 1)),
        ]
        for labels, pools in cases:
            with self.subTest(labels=str(labels)[:40], pools=str(pools)[:40]):
                for machine in (False, True):
                    result = self.invoke(
                        argv, runner_reply(labels, pools), machine=machine, exit_code=3
                    )
                    self.assertIn("invalid_response", result.stderr)

    def test_stored_policy_runner_pools_keep_their_bounds(self):
        policy = EXAMPLES["policy"]
        for pools in ([" "], ["a" * 256], [f"pool{n}" for n in range(65)]):
            with self.subTest(pools=pools[:2]):
                reply = changed("policy", runner_pools=pools)
                self.invoke(SHOW, reply, exit_code=3)
        self.assertEqual(json.loads(self.invoke(SHOW, policy, machine=True).stdout), policy)

    def test_invalid_reports_may_omit_data_the_validator_could_not_produce(self):
        args = preview_args("preview_invalid")[0]
        reply = changed("preview_invalid", files=[], root_sha256="", jobs=[], triggers=[])
        diagnostic = reply["diagnostics"][0]
        reply["diagnostics"] = [
            {k: v for k, v in diagnostic.items() if k not in ("line", "column", "key")}
        ]
        reply["local_dependencies"] = [
            {
                k: v
                for k, v in reply["local_dependencies"][0].items()
                if k not in ("tree_oid", "tree_sha256", "content_tree_sha256")
            }
        ]
        reply["local_dependencies"][0]["using"] = None
        out = self.invoke(args, reply).stdout
        self.assertIn("Root sha256 none", out)
        self.assertIn("  local/action.yml  invalid  action_entry_escape  runs.main", out)
        self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)

    def test_preview_terminal_text_is_inert_and_bounded(self):
        evil = "\x1b[2J\r\u009b\u202e\u2028"
        args = preview_args("preview_invalid")[0]
        reply = changed("preview_invalid")
        base = reply["diagnostics"][0]
        reply["diagnostics"] = [
            dict(base, file=f"f{evil}{n}", key=f"k{evil}", reason=f"r{evil} " + "long " * 200)
            for n in range(55)
        ]
        reply["jobs"] = [dict(reply["jobs"][0], id=f"job{evil}", runs_on=[f"pool{evil}", "b"])]
        reply["changed_pins"]["files_added"] = [f"new{evil}"]
        out = self.invoke(args, reply).stdout
        self.assertTrue(all(c.isprintable() or c == "\n" for c in out), out)
        self.assertTrue(all(len(line) < 600 for line in out.splitlines()))
        self.assertIn("Diagnostics 55", out)
        self.assertIn("  15 more; see gp --json actions workflow validate", out)
        self.assertIn(r"job\x1b[2J\r\x9b\u202e\u2028", out)
        self.assertIn("…", out)
        self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)


class ActionsPolicyWrites(LoopbackCase):
    def test_writes_announce_send_exact_bodies_and_replay_explicitly(self):
        for args, path, fields, key, label in (
            (
                APPROVE,
                ACTIONS + "/approve",
                {"path": CI, "ref": NEW, "version": "2"},
                "approved",
                "Approved policy 13: .github/workflows/ci.yml version 3 at commit " + NEW,
            ),
            (DISABLE, ACTIONS + "/12/disable", {}, "disabled", "Disabled: policy 14 (version 4)"),
        ):
            with self.subTest(args=args):
                reply = EXAMPLES[key]
                lost = self.invoke(args, status=None, exit_code=3, machine=True)
                notice, error = map(json.loads, lost.stderr.splitlines())
                request_id = notice["request_id"]
                self.assertEqual(uuid.UUID(request_id).version, 4)
                self.assertIn("warning", notice)
                self.assertIn("Outcome unknown", error["detail"])
                self.assertIn("--request-id " + request_id, error["detail"])
                self.assertIn("gp actions workflow history", error["detail"])
                original = self.server.calls[0][-1]
                self.assertEqual(original, dict(fields, request_id=request_id))
                self.assertTrue(all(isinstance(value, str) for value in original.values()))
                result = self.invoke([*args, "--request-id", request_id], reply)
                self.assertIn(label, result.stdout)
                self.assertIn("Request ID: " + request_id, result.stderr)
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("POST", path, {}, original))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                machine = self.invoke(args, reply, machine=True)
                self.assertEqual(json.loads(machine.stdout), reply)
                self.invoke(["--anonymous", *args], exit_code=2)
                for bad in (REQUEST.upper(), REQUEST.replace("-", ""), "x"):
                    self.invoke([*args, "--request-id", bad], exit_code=2)

    def test_write_output_explains_revision_pins_and_limits(self):
        approved = self.invoke(APPROVE, EXAMPLES["approved"])
        self.assertIn(
            f"Approve .github/workflows/ci.yml at commit {NEW} as version 3 in repository 7.",
            approved.stderr,
        )
        out = approved.stdout
        self.assertIn("Approval fingerprint " + EXAMPLES["approved"]["approval_fingerprint"], out)
        self.assertIn("Recorded pins 3", out)
        self.assertIn("the server resolved the pins again", out)
        self.assertIn("An enabled policy records approval only.", out)
        first = changed("approved", version=1)
        initial = self.invoke([*APPROVE[:-1], "0"], first)
        self.assertIn("as the first version", initial.stderr)
        self.assertEqual(self.server.calls[0][-1]["version"], "0")
        disabled = self.invoke(DISABLE, EXAMPLES["disabled"])
        self.assertIn("Disable Actions policy 12 in repository 7", disabled.stderr)
        self.assertIn("version 4  disabled", disabled.stdout)
        self.assertIn("approve with --version 4", disabled.stdout)
        self.assertNotIn("An enabled policy", disabled.stdout)

    def test_returned_revision_must_be_the_requested_one(self):
        approved = EXAMPLES["approved"]
        cases = [
            (APPROVE, changed("approved", version=2)),
            (APPROVE, changed("approved", version=4)),
            (APPROVE, changed("approved", source_commit="4" * 40)),
            (APPROVE, changed("approved", path=".github/workflows/other.yml")),
            (APPROVE, changed("approved", enabled=False)),
            (APPROVE, changed("approved", executable=True)),
            (APPROVE, {k: v for k, v in approved.items() if k != "pins"}),
            (APPROVE, EXAMPLES["preview"]),
            (DISABLE, changed("disabled", enabled=True)),
            (DISABLE, changed("disabled", id=12)),
            (DISABLE, changed("disabled", id=11)),
            (DISABLE, changed("disabled", version=1)),
            (DISABLE, changed("disabled", pins=[approved["pins"][1], approved["pins"][0]])),
        ]
        for args, reply in cases:
            with self.subTest(args=args[2], reply=str(reply)[:100]):
                result = self.invoke([*args, "--request-id", REQUEST], reply, exit_code=3)
                self.assertIn("invalid_response", result.stderr)
                self.assertIn("Outcome unknown", result.stderr)
                self.assertIn("--request-id " + REQUEST, result.stderr)

    def test_refusals_use_global_errors_with_recovery_hints(self):
        for args, reply, status, parts in (
            (
                APPROVE,
                EXAMPLES["policy_changed"],
                409,
                [
                    "actions_policy_changed",
                    f"gp actions workflow validate 7 .github/workflows/ci.yml --ref {NEW}",
                ],
            ),
            (DISABLE, EXAMPLES["policy_changed"], 409, ["gp actions workflow list 7"]),
            (DISABLE, EXAMPLES["policy_disabled"], 409, ["gp actions workflow history 7 12"]),
            (APPROVE, EXAMPLES["policy_disabled"], 409, ["actions_policy_disabled"]),
            (
                APPROVE,
                EXAMPLES["approve_unsupported"],
                400,
                ["actions_unsupported", "Review the diagnostics"],
            ),
            (
                APPROVE,
                EXAMPLES["request_id_conflict"],
                409,
                ["Repeat the original command exactly"],
            ),
            (APPROVE, EXAMPLES["forbidden"], 403, ["Only the repository owner", "gp repo show 7"]),
            (DISABLE, EXAMPLES["forbidden"], 403, ["unrestricted account token"]),
            (APPROVE, EXAMPLES["not_found"], 404, ["may not support Actions policies"]),
            (
                DISABLE,
                EXAMPLES["not_found"],
                404,
                ["Check the policy ID with gp actions workflow list 7."],
            ),
            (
                APPROVE,
                dict(code="invalid_credentials", detail="Sign in again."),
                401,
                ["invalid_credentials"],
            ),
        ):
            with self.subTest(args=args[2], code=reply["code"], status=status):
                result = self.invoke(
                    [*args, "--request-id", REQUEST], reply, status=status, exit_code=1
                )
                for part in parts:
                    self.assertIn(part, result.stderr)
                self.assertNotIn("Outcome unknown", result.stderr)
                machine = self.invoke(args, reply, status=status, machine=True, exit_code=1)
                error = json.loads(machine.stderr.splitlines()[-1])
                self.assertEqual((error["code"], error["status"]), (reply["code"], status))
                self.assertEqual(error["detail"], reply["detail"])
        for status, reply in (
            (500, b"<html>"),
            (503, dict(code="service_unavailable", detail="Busy.")),
            (404, b""),
        ):
            with self.subTest(status=status):
                result = self.invoke(DISABLE, reply, status=status, exit_code=1)
                self.assertIn("Outcome unknown", result.stderr)
        self.assertIn("redirect", self.invoke(APPROVE, {}, status=302, exit_code=1).stderr)

    def test_write_arguments_are_strict(self):
        for args in (
            [*APPROVE[:5], "--oid", ("ab" * 20).upper(), "--version", "2"],
            [*APPROVE[:5], "--oid", "5" * 39, "--version", "2"],
            [*APPROVE[:5], "--oid", "main", "--version", "2"],
            [*APPROVE[:5], "--oid", "5" * 64, "--version", "2"],
            [*APPROVE[:5], "--oid", NEW, "--version", "-1"],
            [*APPROVE[:5], "--oid", NEW, "--version", "02"],
            [*APPROVE[:5], "--oid", NEW],
            [*APPROVE[:5], "--version", "2"],
            ["actions", "workflow", "approve", "7", "ci.yml", "--oid", NEW, "--version", "2"],
            [
                "actions",
                "workflow",
                "approve",
                "7",
                CI,
                "--ref",
                "main",
                "--oid",
                NEW,
                "--version",
                "2",
            ],
            ["actions", "workflow", "disable", "7", "0"],
            [*DISABLE, "--version", "3"],
            ["actions", "workflow", "dispatch", "7", "12"],
            ["actions", "workflow", "execute", "7", "12"],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
