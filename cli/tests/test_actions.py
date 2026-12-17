import copy
import json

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
            ["actions", "workflow", "disable", "7", "12"],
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
