"""M4 Actions tests: reviewed action bundles, permissions/grants, scoped smart-HTTP Git,
local REST/GraphQL compatibility APIs, egress gateway, and JS/composite pre/main/post lifecycle.
"""

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from hosting.actions import bundles as actions_bundles
from hosting.actions import events as actions_events
from hosting.actions import grants as actions_grants
from hosting.actions import results as actions_results
from hosting.actions import sources as actions_sources
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionBundle,
    ActionCompatFailure,
    ActionDeploymentStatus,
    ActionGrant,
    ActionJob,
    ActionRun,
    JobAttempt,
    Repository,
)

from .base import git
from .test_actions_m1 import ActionsM1Case
from .test_reviews import key

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import actions_runtime, client as worker_client, executor as worker_executor
from workers.actions.confinement import IsolatedJobWorkspace


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_node_checkout_bundle(version_tag="v4"):
    """Build a realistic MIT-licensed Node.js checkout action bundle with main + post credential cleanup."""
    action_yml = f"""name: Checkout ({version_tag})
inputs:
  ref:
    default: ''
  persist-credentials:
    default: 'true'
  fetch-depth:
    default: '1'
runs:
  using: node20
  main: main.js
  post: post.js
"""
    main_js = r"""
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

const serverUrl = process.env.GITHUB_SERVER_URL;
const repo = process.env.GITHUB_REPOSITORY;
const token = process.env.GITHUB_TOKEN || "";
const ref = process.env.INPUT_REF || process.env.GITHUB_SHA || "HEAD";
const persist = (process.env.INPUT_PERSIST_CREDENTIALS || "true") !== "false";
const depth = process.env.INPUT_FETCH_DEPTH || "1";
const ws = process.env.GITHUB_WORKSPACE || process.cwd();

const auth = Buffer.from("x-access-token:" + token).toString("base64");
const url = `${serverUrl}/${repo}.git`;
const authHeader = `AUTHORIZATION: basic ${auth}`;

execFileSync("git", ["init", "-q"], { cwd: ws, stdio: "inherit" });
execFileSync("git", ["remote", "add", "origin", url], { cwd: ws, stdio: "inherit" });
const fetchArgs = ["-c", `http.${serverUrl}/.extraheader=${authHeader}`, "fetch", "--no-tags"];
if (depth !== "0") {
  fetchArgs.push("--depth", depth);
}
fetchArgs.push("origin", ref);
execFileSync("git", fetchArgs, { cwd: ws, stdio: "inherit" });
execFileSync("git", ["checkout", "-q", "FETCH_HEAD"], { cwd: ws, stdio: "inherit" });

if (persist) {
  execFileSync("git", ["config", `http.${serverUrl}/.extraheader`, authHeader], { cwd: ws, stdio: "inherit" });
  fs.appendFileSync(process.env.GITHUB_STATE, "persisted=true\n");
} else {
  fs.appendFileSync(process.env.GITHUB_STATE, "persisted=false\n");
}
console.log("::group::Checkout summary");
console.log(`Checked out ${ref} (persist=${persist})`);
console.log("::endgroup::");
"""
    post_js = r"""
const { execFileSync, spawnSync } = require("child_process");
const serverUrl = process.env.GITHUB_SERVER_URL;
const ws = process.env.GITHUB_WORKSPACE || process.cwd();
if (process.env.STATE_persisted === "true") {
  const key = `http.${serverUrl}/.extraheader`;
  const options = { cwd: ws, stdio: "ignore", timeout: 5000 };
  const headerStatus = () => spawnSync("git", ["config", "--local", "--get-all", key], options).status;
  if (headerStatus() !== 0) throw new Error("Checkout did not persist the header");
  execFileSync("git", ["config", "--local", "--unset-all", key], options);
  if (headerStatus() !== 1) throw new Error("Checkout did not remove the header");
  console.log("POST_CLEANED_CREDENTIALS=true");
} else {
  console.log("POST_NO_CREDENTIALS_TO_CLEAN=true");
}
"""
    return actions_bundles.pack_files_tar_gz(
        {"action.yml": action_yml, "main.js": main_js, "post.js": post_js},
        root_prefix=f"actions-checkout-{version_tag}",
    )


def _make_pre_main_post_bundle(*, fail_post=False):
    action_yml = """name: Lifecycle Test
inputs:
  greeting:
    default: hello
runs:
  using: node20
  pre: pre.js
  main: main.js
  post: post.js
  post-if: always()
"""
    pre_js = r"""
const fs = require("fs");
console.log("PHASE=pre");
fs.appendFileSync(process.env.GITHUB_STATE, "from_pre=ready_42\n");
"""
    main_js = r"""
const fs = require("fs");
console.log("PHASE=main state=" + (process.env.STATE_from_pre || ""));
console.log("::add-mask::super-secret-inline-99");
console.log("leaked=super-secret-inline-99 token=" + (process.env.GITHUB_TOKEN || ""));
console.log("::warning file=src/app.py,line=12::deprecated API call");
fs.appendFileSync(process.env.GITHUB_OUTPUT, "multi<<EOF\nline-a\nline-b\nEOF\n");
fs.appendFileSync(process.env.GITHUB_STATE, "from_main=done_99\n");
console.log("::save-state name=stdout_state::via_stdout");
console.log("::add-mask::mline-first%0Amline-second");
console.log("second-line=mline-second");
// Confinement evidence: these must describe the sandbox, not the supervisor host.
const routes = fs.readFileSync("/proc/net/route", "utf8").trim().split("\n").length - 1;
console.log(`SANDBOX action_path=${process.env.GITHUB_ACTION_PATH} cwd=${process.cwd()} home_visible=${fs.existsSync("/home")} routes=${routes}`);
const sock = require("net").connect({ host: "192.0.2.1", port: 80 });
sock.setTimeout(2000);
sock.on("connect", () => { console.log("EXTERNAL_NET=reachable"); sock.destroy(); });
sock.on("timeout", () => { console.log("EXTERNAL_NET=timeout"); sock.destroy(); });
sock.on("error", (e) => console.log("EXTERNAL_NET=" + e.code));
"""
    post_js = (
        r"""
console.log("PHASE=post state=" + (process.env.STATE_from_main || "") + " stdout_state=" + (process.env.STATE_stdout_state || "none"));
process.exit(1);
"""
        if fail_post
        else r"""
console.log("PHASE=post state=" + (process.env.STATE_from_main || "") + " stdout_state=" + (process.env.STATE_stdout_state || "none"));
"""
    )
    return actions_bundles.pack_files_tar_gz(
        {"action.yml": action_yml, "pre.js": pre_js, "main.js": main_js, "post.js": post_js},
        root_prefix="lifecycle-action",
    )


class ActionsM4Tests(ActionsM1Case):
    def setUp(self):
        super().setUp()
        self.repo_row = Repository.objects.get(pk=self.repo["id"])
        self.image_digest = "a" * 64
        self.pool = actions_workers.enroll_pool(
            name="linux-m4",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=self.image_digest,
            enabled=True,
            egress_policy="gateway_only",
            max_concurrent_jobs=2,
            job_timeout_seconds=120,
            run_timeout_seconds=300,
        )
        self.sup, self.sup_token = actions_workers.enroll_supervisor(
            self.pool, "sup-m4", machine_id="machine-m4-01"
        )
        self.enforcement = {
            "cgroup_v2": True,
            "swap_zero": True,
            "io_controller": True,
            "scratch_enforced": True,
            "effective_limits_verified": True,
            "gateway_only": True,
            "pids_max": 256,
            "memory_mib": 1024,
            "scratch_mib": 1024,
        }

    def _approve(self, path, ref, version=0):
        r = self.approve_req(path, ref=ref, version=version)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def _create_active_claim_and_grants(self, *, permissions=None, merge_ref="", source_commit=None):
        wf = """name: M4 Helper
on:
  workflow_dispatch:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
        c = source_commit or self.commit_files({".github/workflows/m4h.yml": wf, "base.txt": "from-base\n"}, "m4h")
        pol = self._approve(".github/workflows/m4h.yml", c)
        with override_settings(ACTIONS_ENABLED=True):
            d = self.owner.post(
                f"{self.actions_url}/{pol['id']}/dispatch",
                json.dumps({"request_id": key(), "ref": c, "inputs": {}}),
                content_type="application/json",
            )
            self.assertEqual(d.status_code, 200, d.content)
            claimed = actions_workers.poll_and_claim(
                self.sup,
                machine_id="machine-m4-01",
                scope_id=f"scope-{key()[:8]}",
                image_digest=self.image_digest,
                protocol_version=1,
                enforcement=self.enforcement,
            )
            self.assertIsNotNone(claimed["job"])
            claim = JobAttempt.objects.select_related("job").get(claim_id=claimed["job"]["claim_id"])
            self.permit_message_id = f"p-{key()[:8]}"
            permit = actions_workers.issue_permit(
                self.sup, claim.claim_id, message_id=self.permit_message_id
            )
            if permissions is not None:
                issued = actions_grants.issue_claim_grants(claim, scopes=permissions)
                permit["grants"]["github_token"] = issued["api_token"]
                permit["grants"]["transfer_token"] = issued["transfer_token"]
                permit["grants"]["runtime_token"] = issued["runtime_token"]
            if merge_ref:
                # Attach synthetic merge ref via ActionSourcePin for the dispatched source_commit
                actions_sources.pin_source_commit(
                    self.repo_row, event=None, ref=merge_ref, commit_oid=c
                )
            return claim, permit

    def test_bundle_precedence_moved_pins_and_local_rehash(self):
        b_tag = _make_node_checkout_bundle("v4-tag")
        b_branch = _make_node_checkout_bundle("v4-branch")
        tag_commit = "1" * 40
        branch_commit = "2" * 40
        actions_bundles.register_bundle(
            repository="actions/checkout",
            requested_ref="v4",
            ref_kind="branch",
            resolved_commit=branch_commit,
            archive_bytes=b_branch,
            reviewed_by=self.owner_user,
        )
        actions_bundles.register_bundle(
            repository="actions/checkout",
            requested_ref="v4",
            ref_kind="tag",
            resolved_commit=tag_commit,
            archive_bytes=b_tag,
            reviewed_by=self.owner_user,
        )
        # Documented precedence: tag beats branch when both exist
        res = actions_bundles.resolve_remote_action("actions/checkout@v4")
        self.assertEqual(res["ref_kind"], "tag")
        self.assertEqual(res["resolved_commit"], tag_commit)

        # Moved mapping rejected when expected_commit differs
        with self.assertRaises(Exception) as ctx:
            actions_bundles.resolve_remote_action("actions/checkout@v4", expected_commit="3" * 40)
        self.assertEqual(getattr(ctx.exception, "code", ""), "actions_pin_moved")

        # Unreviewed remote action fails closed
        with self.assertRaises(Exception) as ctx2:
            actions_bundles.resolve_remote_action("evil/unreviewed@v1")
        self.assertEqual(getattr(ctx2.exception, "code", ""), "actions_bundle_unreviewed")

        # Local action directory re-hashing detects post-checkout tampering
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / ".github" / "actions" / "local"
            d.mkdir(parents=True)
            (d / "action.yml").write_text("name: L\nruns:\n  using: node20\n  main: index.js\n")
            (d / "index.js").write_text("console.log('clean');\n")
            h1 = actions_runtime.hash_workspace_action_dir(td, ".github/actions/local")
            (d / "index.js").write_text("console.log('TAMPERED');\n")
            h2 = actions_runtime.hash_workspace_action_dir(td, ".github/actions/local")
            self.assertNotEqual(h1, h2)

    def test_permissions_matrix_ceilings_rotation_revocation_and_renewal(self):
        # Default is contents: read only
        p_def = actions_grants.compute_effective_permissions()
        self.assertEqual(p_def["contents"], "read")
        self.assertEqual(p_def["issues"], "none")
        self.assertEqual(p_def["checks"], "none")

        # {} -> everything none
        p_empty = actions_grants.compute_effective_permissions(workflow_spec={})
        self.assertTrue(all(v == "none" for v in p_empty.values()))

        # Explicit map: unspecified scopes become none
        p_explicit = actions_grants.compute_effective_permissions(
            workflow_spec="read-all",
            job_spec={"pull-requests": "read"},
        )
        self.assertEqual(p_explicit["pull-requests"], "read")
        self.assertEqual(p_explicit["contents"], "none")

        # write-all is capped by operator (checks NEVER write!) and repo policy ceiling
        p_capped = actions_grants.compute_effective_permissions(
            workflow_spec="write-all",
            repo_policy_ceiling={"contents": "write", "checks": "write", "deployments": "write"},
        )
        self.assertEqual(p_capped["checks"], "none")
        self.assertEqual(p_capped["contents"], "write")
        self.assertEqual(p_capped["deployments"], "write")

        # Untrusted fork ceiling restricts to contents: read only
        p_fork = actions_grants.compute_effective_permissions(
            workflow_spec="write-all",
            repo_policy_ceiling="write-all",
            event_trust="untrusted_fork",
        )
        self.assertEqual(p_fork["contents"], "read")
        self.assertEqual(p_fork["deployments"], "none")

        # Unsupported scope rejected
        with self.assertRaises(Exception) as bad:
            actions_grants.compute_effective_permissions(workflow_spec={"admin": "write"})
        self.assertEqual(getattr(bad.exception, "code", ""), "actions_unsupported_permission")

        # Live grants: distinct api_git vs transfer, renewal, revocation on cancel, native route rejection
        claim, permit = self._create_active_claim_and_grants(
            permissions=actions_grants.compute_effective_permissions(
                workflow_spec={"contents": "read", "deployments": "write", "pull-requests": "read", "actions": "read"},
                repo_policy_ceiling="write-all",
            )
        )
        gh_tok = permit["grants"]["github_token"]
        tr_tok = permit["grants"]["transfer_token"]
        self.assertNotEqual(gh_tok, tr_tok)

        # Compatibility token MUST NOT authenticate on native /api/v1/* endpoints!
        native_res = self.client.get(
            f"/api/v1/repos/{self.repo_row.pk}", HTTP_AUTHORIZATION=f"Bearer {gh_tok}"
        )
        self.assertEqual(native_res.status_code, 401)

        # Transfer token cannot access REST compat API; api_git token cannot renew transfer grant
        wrong_kind = self.client.get(
            f"/_actions/api/v3/repos/lab/{self.repo_row.name}",
            HTTP_AUTHORIZATION=f"Bearer {tr_tok}",
        )
        self.assertEqual(wrong_kind.status_code, 403)

        # Renew transfer grant succeeds while active and revokes old transfer grant
        renew = self.client.post(
            "/_actions/runtime/grants/renew",
            data=b"{}",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tr_tok}",
        )
        self.assertEqual(renew.status_code, 200, renew.content)
        new_tr = renew.json()["token"]
        self.assertNotEqual(new_tr, tr_tok)
        # Old transfer token is immediately invalid after renewal
        old_renew = self.client.post(
            "/_actions/runtime/grants/renew",
            data=b"{}",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tr_tok}",
        )
        self.assertEqual(old_renew.status_code, 401)

        # Direct SQLite triggers block DELETE and immutable tampering on ActionGrant
        g = ActionGrant.objects.filter(claim=claim).first()
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("DELETE FROM hosting_actiongrant WHERE id=?", (g.pk,))
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("UPDATE hosting_actiongrant SET kind='oidc' WHERE id=?", (g.pk,))

        # Cancellation immediately revokes all grants
        with override_settings(ACTIONS_ENABLED=True):
            cancel_r = self.owner.post(
                f"{self.actions_url}/runs/{claim.job.attempt.run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(cancel_r.status_code, 200)
        after_cancel = self.client.get(
            f"/_actions/api/v3/repos/lab/{self.repo_row.name}",
            HTTP_AUTHORIZATION=f"Bearer {gh_tok}",
        )
        self.assertEqual(after_cancel.status_code, 401)

    def test_compat_rest_graphql_pagination_limits_and_egress_gateway(self):
        # Create second repository to prove cross-repo refusal
        other = self.owner.post(
            "/api/v1/repos",
            json.dumps({"name": "other-repo"}),
            content_type="application/json",
        )
        self.assertEqual(other.status_code, 200)

        # Create 2 PRs to test pagination & Link headers
        c1 = self.commit_files({"base.txt": "base\n", ".github/workflows/m4h.yml": "name: H\non:\n  workflow_dispatch:\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"}, "base")
        git(self.work, "checkout", "-b", "feat-1")
        self.commit_files({"f1.txt": "1\n"}, "f1", branch="feat-1")
        git(self.work, "checkout", "main")
        git(self.work, "checkout", "-b", "feat-2")
        self.commit_files({"f2.txt": "2\n"}, "f2", branch="feat-2")
        git(self.work, "checkout", "main")
        for br, title in (("feat-1", "PR One"), ("feat-2", "PR Two")):
            pr = self.owner.post(
                self.url + "/pulls",
                json.dumps({"title": title, "body": "b", "base": "main", "head": br, "request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(pr.status_code, 200)

        claim, permit = self._create_active_claim_and_grants(
            permissions=actions_grants.compute_effective_permissions(
                workflow_spec={"contents": "read", "pull-requests": "read", "actions": "read", "deployments": "write"},
                repo_policy_ceiling="write-all",
            ),
            source_commit=c1,
        )
        gh_tok = permit["grants"]["github_token"]
        hdr = {"HTTP_AUTHORIZATION": f"Bearer {gh_tok}"}

        # REST repo, ref, commit, paginated pulls, actions runs, artifacts, deployment statuses
        r_repo = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}", **hdr)
        self.assertEqual(r_repo.status_code, 200)
        self.assertEqual(r_repo.json()["full_name"], f"lab/{self.repo_row.name}")

        r_ref = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/git/ref/heads/main", **hdr)
        self.assertEqual(r_ref.status_code, 200)
        self.assertEqual(r_ref.json()["object"]["sha"], c1)

        r_commit = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/commits/{c1}", **hdr)
        self.assertEqual(r_commit.status_code, 200)
        self.assertEqual(r_commit.json()["sha"], c1)

        r_pulls = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/pulls?per_page=1&page=1", **hdr)
        self.assertEqual(r_pulls.status_code, 200)
        self.assertEqual(len(r_pulls.json()["items"]), 1)
        self.assertIn('rel="next"', r_pulls["Link"])

        r_runs = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/actions/runs", **hdr)
        self.assertEqual(r_runs.status_code, 200)
        self.assertGreaterEqual(r_runs.json()["total_count"], 1)

        # A status needs a deployment of the job's own run (test_actions_m7_deployments covers one).
        r_dep = self.client.post(
            f"/_actions/api/v3/repos/lab/{self.repo_row.name}/deployments/1/statuses",
            json.dumps({"state": "success", "environment": "staging", "description": "ok"}),
            content_type="application/json",
            **hdr,
        )
        self.assertEqual(r_dep.status_code, 404, r_dep.content)
        self.assertEqual(ActionDeploymentStatus.objects.filter(repo=self.repo_row, deployment_id=1).count(), 0)

        # Cross-repo request refused with 403
        r_cross = self.client.get("/_actions/api/v3/repos/lab/other-repo", **hdr)
        self.assertEqual(r_cross.status_code, 403)

        # Unsupported REST route fails explicitly with 501 + records ActionCompatFailure
        r_unsup = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/checks/runs", **hdr)
        self.assertEqual(r_unsup.status_code, 501)
        self.assertTrue(
            ActionCompatFailure.objects.filter(claim=claim, surface="rest", code="actions_compat_unsupported").exists()
        )

        # Bounded GraphQL: allowed query succeeds
        gql_ok = self.client.post(
            "/_actions/graphql",
            json.dumps(
                {
                    "query": (
                        f'query {{ repository(owner: "lab", name: "{self.repo_row.name}") '
                        f'{{ id name nameWithOwner defaultBranchRef {{ name target {{ oid }} }} '
                        f'pullRequest(number: 1) {{ number title state headRefOid baseRefOid }} }} }}'
                    )
                }
            ),
            content_type="application/json",
            **hdr,
        )
        self.assertEqual(gql_ok.status_code, 200, gql_ok.content)
        gdata = gql_ok.json()["data"]["repository"]
        self.assertEqual(gdata["defaultBranchRef"]["target"]["oid"], c1)
        self.assertEqual(gdata["pullRequest"]["number"], 1)

        # GraphQL rejects mutations, introspection, cross-repo, unknown field, and excess cost
        for bad_q, expected_code in (
            ('mutation { deleteRepository(id: "1") { id } }', 403),
            ('{ __schema { types { name } } }', 403),
            ('{ repository(owner: "lab", name: "other-repo") { name } }', 403),
            (f'{{ repository(owner: "lab", name: "{self.repo_row.name}") {{ secretField }} }}', 400),
        ):
            r_bad = self.client.post(
                "/_actions/graphql",
                json.dumps({"query": bad_q}),
                content_type="application/json",
                **hdr,
            )
            self.assertEqual(r_bad.status_code, expected_code, r_bad.content)

        # PrivateOrigin enforces JSON_LIMIT on /_actions/graphql without widening /api/
        oversized = b"x" * (128 * 1024)
        r_big = self.client.post(
            "/_actions/graphql",
            data=oversized,
            content_type="application/json",
            **hdr,
        )
        self.assertEqual(r_big.status_code, 413)

        # Egress gateway blocks hardcoded github.com / api.github.com by default
        gw = actions_runtime.JobEgressGateway("http://127.0.0.1:9")
        gw_url = gw.start()
        try:
            opener = build_opener(ProxyHandler({"http": gw_url, "https": gw_url}))
            with self.assertRaises(HTTPError) as blocked:
                opener.open("http://api.github.com/repos/actions/checkout", timeout=5)
            self.assertEqual(blocked.exception.code, 403)
        finally:
            gw.stop()

    def _hdr(self, token):
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _observe(self, claim, seq, kind, payload):
        return actions_results.record_observation(
            self.sup,
            claim.claim_id,
            sequence=seq,
            message_id=f"o-{seq}-{key()[:8]}",
            kind=kind,
            job_digest=claim.job_digest,
            machine_id=claim.machine_id,
            scope_id=claim.scope_id,
            payload=payload,
        )

    def test_round1_compat_failure_fails_job_even_when_steps_succeed(self):
        claim, permit = self._create_active_claim_and_grants(
            permissions=actions_grants.compute_effective_permissions(workflow_spec={"contents": "read"})
        )
        gh_tok = permit["grants"]["github_token"]
        unsupported = self.client.get(
            f"/_actions/api/v3/repos/lab/{self.repo_row.name}/checks/runs", **self._hdr(gh_tok)
        )
        self.assertEqual(unsupported.status_code, 501)
        claim.refresh_from_db()
        self._observe(claim, 1, "launch_ack", {"permit_id": permit["permit_id"]})
        self._observe(claim, 2, "step_start", {"ordinal": 1, "phase": "main"})
        self._observe(claim, 3, "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0, "log": "ok\n"})
        self._observe(
            claim,
            4,
            "cleanup_proof",
            {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
        )
        self._observe(claim, 5, "complete", {})
        job = ActionJob.objects.get(pk=claim.job_id)
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.conclusion, "failure")
        self.assertEqual(job.reason, "compat_unsupported")

    def test_round1_approval_ceiling_admits_requested_reads_and_never_writes(self):
        self.assertEqual(actions_grants.approval_ceiling(None, [None]), {"contents": "read"})
        ceiling = actions_grants.approval_ceiling(
            {"contents": "read"},
            [{"actions": "read", "pull-requests": "write"}, None, {"checks": "write", "deployments": "write"}],
        )
        self.assertEqual(
            ceiling,
            {"actions": "read", "contents": "read", "deployments": "read", "pull-requests": "read"},
        )
        self.assertNotIn("checks", ceiling)

        wf = """name: Read Scopes
on:
  workflow_dispatch:
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
        c = self.commit_files({".github/workflows/reads.yml": wf}, "reads")
        pol = self._approve(".github/workflows/reads.yml", c)
        with override_settings(ACTIONS_ENABLED=True):
            d = self.owner.post(
                f"{self.actions_url}/{pol['id']}/dispatch",
                json.dumps({"request_id": key(), "ref": c, "inputs": {}}),
                content_type="application/json",
            )
        self.assertEqual(d.status_code, 200, d.content)

    def test_round1_rest_commit_hidden_unless_reachable_from_scoped_refs(self):
        from hosting.git import repository_path

        claim, permit = self._create_active_claim_and_grants(
            permissions=actions_grants.compute_effective_permissions(workflow_spec={"contents": "read"})
        )
        bare = str(repository_path(self.repo_row))
        env = {**os.environ, "GIT_DIR": bare}
        tree = subprocess.check_output(["git", "mktree"], input="", env=env, text=True).strip()
        orphan = subprocess.check_output(
            ["git", "-c", "user.name=x", "-c", "user.email=x@example.test", "commit-tree", tree, "-m", "orphan"],
            env=env,
            text=True,
        ).strip()
        hdr = self._hdr(permit["grants"]["github_token"])
        hidden = self.client.get(f"/_actions/api/v3/repos/lab/{self.repo_row.name}/commits/{orphan}", **hdr)
        self.assertEqual(hidden.status_code, 404, hidden.content)
        self.assertEqual(hidden.json()["code"], "commit_not_found")
        visible = self.client.get(
            f"/_actions/api/v3/repos/lab/{self.repo_row.name}/commits/{claim.job.attempt.run.source_commit}",
            **hdr,
        )
        self.assertEqual(visible.status_code, 200, visible.content)

    def test_round1_api_rate_limit_is_enforced_per_grant(self):
        claim, permit = self._create_active_claim_and_grants(
            permissions=actions_grants.compute_effective_permissions(workflow_spec={"contents": "read"})
        )
        hdr = self._hdr(permit["grants"]["github_token"])
        url = f"/_actions/api/v3/repos/lab/{self.repo_row.name}"
        first = self.client.get(url, **hdr)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first["X-RateLimit-Remaining"], str(actions_grants.API_RATE_LIMIT_PER_GRANT - 1))
        ActionGrant.objects.filter(claim=claim, kind="api_git").update(
            request_count=actions_grants.API_RATE_LIMIT_PER_GRANT - 1
        )
        last = self.client.get(url, **hdr)
        self.assertEqual(last.status_code, 200)
        self.assertEqual(last["X-RateLimit-Remaining"], "0")
        limited = self.client.get(url, **hdr)
        self.assertEqual(limited.status_code, 403)
        self.assertEqual(limited.json()["code"], "actions_rate_limited")
        self.assertEqual(limited["X-RateLimit-Remaining"], "0")
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(
                    "UPDATE hosting_actiongrant SET request_count=0 WHERE claim_id=? AND kind='api_git'",
                    (claim.pk,),
                )

    def test_round1_permit_replay_reissues_grants_and_revokes_prior(self):
        claim, permit = self._create_active_claim_and_grants()
        first_tok = permit["grants"].get("github_token")
        self.assertTrue(first_tok)
        with override_settings(ACTIONS_ENABLED=True):
            replay = actions_workers.issue_permit(self.sup, claim.claim_id, message_id=self.permit_message_id)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["permit_id"], permit["permit_id"])
        new_tok = replay["grants"].get("github_token")
        self.assertTrue(new_tok)
        self.assertNotEqual(new_tok, first_tok)
        url = f"/_actions/api/v3/repos/lab/{self.repo_row.name}"
        self.assertEqual(self.client.get(url, **self._hdr(first_tok)).status_code, 401)
        self.assertEqual(self.client.get(url, **self._hdr(new_tok)).status_code, 200)

    def test_round1_replaced_bundle_bytes_require_reapproval(self):
        commit = "4" * 40
        common = dict(
            repository="example/lifecycle",
            requested_ref=commit,
            ref_kind="commit",
            resolved_commit=commit,
            reviewed_by=self.owner_user,
        )
        actions_bundles.register_bundle(archive_bytes=_make_pre_main_post_bundle(fail_post=False), **common)
        wf = f"""name: Bundle Bound
on:
  workflow_dispatch:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: example/lifecycle@{commit}
"""
        c = self.commit_files({".github/workflows/bundle.yml": wf}, "bundle")
        pol = self._approve(".github/workflows/bundle.yml", c)

        def dispatch():
            with override_settings(ACTIONS_ENABLED=True):
                return self.owner.post(
                    f"{self.actions_url}/{pol['id']}/dispatch",
                    json.dumps({"request_id": key(), "ref": c, "inputs": {}}),
                    content_type="application/json",
                )

        self.assertEqual(dispatch().status_code, 200)
        actions_bundles.register_bundle(archive_bytes=_make_pre_main_post_bundle(fail_post=True), **common)
        swapped = dispatch()
        self.assertEqual(swapped.status_code, 409, swapped.content)
        # The approval fingerprint binds the bundle's content digest, so replaced bytes stop matching the
        # approved revision before the scheduler's own digest comparison is reached.
        self.assertEqual(swapped.json()["code"], "actions_approval_mismatch")


class _GatewayClient:
    """Raw HTTP/1.1 requests to a started job gateway, so the exact status, headers and body are visible."""

    def _raw(self, gw, method, path):
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as sock:
            sock.sendall(f"{method} {path} HTTP/1.1\r\nHost: gw\r\nConnection: close\r\n\r\n".encode())
            chunks = []
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
        return int(lines[0].split()[1]), headers, body

    def _gateway(self, upstream_url):
        gw = actions_runtime.JobEgressGateway(upstream_url)
        gw.start()
        self.addCleanup(gw.stop)
        return gw


class EgressGatewayHeadTests(_GatewayClient, SimpleTestCase):
    """HEAD replies describe the GET body without sending it, on every gateway branch."""

    MISSING = b'{"message":"not found"}'

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        missing = self.MISSING

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(missing)))
                self.end_headers()
                if self.command == "GET":
                    self.wfile.write(missing)

            do_HEAD = do_GET

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

    def test_head_error_replies_carry_length_and_no_body(self):
        host, port = self.upstream.server_address
        gw = self._gateway(f"http://{host}:{port}")
        status, headers, body = self._raw(gw, "GET", "/twirp/missing")
        self.assertEqual((status, headers["content-length"], body), (404, str(len(self.MISSING)), self.MISSING))
        status, headers, body = self._raw(gw, "HEAD", "/twirp/missing")
        self.assertEqual((status, headers["content-length"], body), (404, str(len(self.MISSING)), b""))

        status, headers, get_body = self._raw(gw, "GET", "/elsewhere")
        self.assertEqual((status, headers["content-length"]), (403, str(len(get_body))))
        status, headers, body = self._raw(gw, "HEAD", "/elsewhere")
        self.assertEqual((status, headers["content-length"], body), (403, str(len(get_body)), b""))
        status, _, body = self._raw(gw, "HEAD", "http://api.github.com/repos")
        self.assertEqual((status, body), (403, b""))

        dead = self._gateway("http://127.0.0.1:9")
        status, headers, body = self._raw(dead, "HEAD", "/twirp/missing")
        self.assertEqual(status, 502)
        self.assertEqual(body, b"")
        self.assertGreater(int(headers["content-length"]), 0)


class GatewayDownloadHeaderTests(_GatewayClient, SimpleTestCase):
    """Review round 1 (Sol, at 1d1a026): the gateway dropped the headers that name a raw
    artifact file and keep a signed download from rendering in a browser."""

    HEADERS = {
        "content-disposition": "attachment; filename=\"r.txt\"; filename*=UTF-8''r.txt",
        "content-security-policy": "sandbox; default-src 'none'",
        "x-content-type-options": "nosniff",
    }

    def test_download_headers_reach_the_job(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        headers = self.HEADERS

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        host, port = upstream.server_address
        status, received, body = self._raw(self._gateway(f"http://{host}:{port}"), "GET", "/_actions/runtime/blob/t")
        self.assertEqual((status, body), (200, b"ok"))
        self.assertEqual({k: received.get(k) for k in headers}, headers)


class GatewayRedirectTests(_GatewayClient, SimpleTestCase):
    """A redirect to a signed transfer URL reaches the client, naming the gateway; others are followed."""

    SIGNED = "/_actions/runtime/blob/" + "b" * 32 + "?sp=r&se=1&rg=7&sig=" + "a" * 64

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        signed, hits = self.SIGNED, []
        self.hits = hits

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits.append(self.path)
                origin = "http://%s:%d" % self.server.server_address
                if self.path == "/_actions/api/v3/zip":
                    self.send_response(302)
                    self.send_header("Location", origin + signed)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/_actions/api/v3/moved":
                    self.send_response(302)
                    self.send_header("Location", "/_actions/api/v3/target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "8")
                    self.end_headers()
                    self.wfile.write(b"followed")

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

    def test_transfer_redirects_are_relayed_and_others_followed(self):
        host, port = self.upstream.server_address
        gw = self._gateway(f"http://{host}:{port}")
        status, headers, body = self._raw(gw, "GET", "/_actions/api/v3/zip")
        self.assertEqual((status, headers["location"], body), (302, f"http://{gw.listen_netloc}{self.SIGNED}", b""))
        self.assertEqual(self.hits, ["/_actions/api/v3/zip"])
        status, headers, body = self._raw(gw, "GET", "/_actions/api/v3/moved")
        self.assertEqual((status, body), (200, b"followed"))
        self.assertNotIn("location", headers)


class SignedUrlRewriteTests(SimpleTestCase):
    def test_artifact_and_cache_transfer_urls_point_at_the_gateway(self):
        gw = actions_runtime.JobEgressGateway("http://control:8000")
        own = "http://127.0.0.1:4000"
        query = "?sp=w&se=1&sig=" + "a" * 64
        body = json.dumps(
            {
                "signed_upload_url": "http://control:8000/_actions/runtime/cache/" + "c" * 32 + query,
                "signed_url": "http://other-spelling/_actions/runtime/blob/" + "b" * 32 + query,
                "signed_download_url": "http://control:8000/elsewhere/x",
            }
        ).encode()
        rewritten = json.loads(gw.local_blob_urls(body, own))
        self.assertEqual(rewritten["signed_upload_url"], own + "/_actions/runtime/cache/" + "c" * 32 + query)
        self.assertEqual(rewritten["signed_url"], own + "/_actions/runtime/blob/" + "b" * 32 + query)
        self.assertEqual(rewritten["signed_download_url"], "http://control:8000/elsewhere/x")


class WorkflowCommandProcessorBoundsTests(SimpleTestCase):
    MATCHER = json.dumps(
        {
            "problemMatcher": [
                {
                    "owner": "lint",
                    "pattern": [{"regexp": r"^(\S+):(\d+): (.*)$", "file": 1, "line": 2, "message": 3}],
                }
            ]
        }
    )
    REDOS = json.dumps(
        {"problemMatcher": [{"owner": "slow", "pattern": [{"regexp": r"^(a+)+$", "message": 1}]}]}
    )

    def test_stop_commands_matchers_and_masks_persist_across_steps(self):
        proc = actions_runtime.WorkflowCommandProcessor(file_reader=lambda _path: self.MATCHER)
        proc.process_output("::add-matcher::.github/lint.json\n::add-mask::s3cr3t\n::stop-commands::tok123\n")
        proc.begin_step()
        out = proc.process_output("::error::still-literal\nsrc/a.py:7: bad s3cr3t\n::tok123::\n::error::now-live\n")
        self.assertIn("::error::still-literal", out)
        self.assertNotIn("s3cr3t", out)
        levels = [(a["level"], a.get("matcher", ""), a["message"]) for a in proc.annotations]
        self.assertIn(("error", "lint", "bad ***"), levels)
        self.assertIn(("error", "", "now-live"), levels)
        self.assertNotIn("still-literal", [a["message"] for a in proc.annotations])

    def test_multiline_mask_masks_each_line(self):
        proc = actions_runtime.WorkflowCommandProcessor()
        proc.process_output("::add-mask::first-part%0Asecond-part\n")
        self.assertEqual(proc.process_output("a=first-part\nb=second-part\n"), "a=***\nb=***\n")

    def test_catastrophic_matcher_regex_is_bounded(self):
        proc = actions_runtime.WorkflowCommandProcessor(file_reader=lambda _path: self.REDOS)
        proc.process_output("::add-matcher::slow.json\n")
        started = time.monotonic()
        proc.process_output("a" * 64 + "!\n")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, actions_runtime.MATCHER_TIMEOUT_SECONDS + 3)
        self.assertTrue(
            any(a["level"] == "warning" and "limit" in a["message"] for a in proc.annotations),
            proc.annotations,
        )


class ActionsM4LiveServerTests(SimpleTestCase):
    """Real Waitress + on-disk WAL SQLite + real git smart-HTTP + real Node.js JS/composite E2E."""

    def test_scoped_git_checkout_synthetic_merge_and_end_to_end_js_composite_lifecycle(self):
        python_bin = sys.executable
        backend_dir = REPO_ROOT / "backend"
        with tempfile.TemporaryDirectory(prefix="gp-m4-e2e-") as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            data_dir.mkdir(mode=0o700)
            work_dir = tmp_path / "work"
            work_dir.mkdir(mode=0o700)
            scratch = tmp_path / "scratch"
            scratch.mkdir(mode=0o700)

            port = _free_port()
            base_url = f"http://127.0.0.1:{port}"
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "GIT_PLATFORM_DATA": str(data_dir),
                "GIT_PLATFORM_ACTIONS_ENABLED": "1",
                "DJANGO_SETTINGS_MODULE": "hosting.settings",
            }

            subprocess.check_call(
                [python_bin, "-B", "manage.py", "migrate", "--noinput"],
                cwd=backend_dir,
                env=env,
                stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [python_bin, "-B", "manage.py", "create_user", "lab", "--password-stdin"],
                input="pw-lab-123456\n",
                text=True,
                cwd=backend_dir,
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )

            # Seed repo, branches, synthetic merge M, reviewed bundles, policies, pool, and supervisor in on-disk DB
            b_co4_b64 = base64.b64encode(_make_node_checkout_bundle("v4")).decode("ascii")
            b_life_ok_b64 = base64.b64encode(_make_pre_main_post_bundle(fail_post=False)).decode("ascii")
            b_life_fail_b64 = base64.b64encode(_make_pre_main_post_bundle(fail_post=True)).decode("ascii")

            seed_code = f"""
import base64, json, subprocess
from pathlib import Path
import django
django.setup()
from django.contrib.auth.models import User
from django.test import Client
from hosting.actions import bundles, grants, sources, workers
from hosting.git import initialize, repository_path
from hosting.models import JobAttempt, Repository
from uuid import uuid4

owner = User.objects.get(username="lab")
c = Client(HTTP_HOST="127.0.0.1")
assert c.login(username="lab", password="pw-lab-123456")
r = c.post("/api/v1/repos", json.dumps({{"name": "relay"}}), content_type="application/json")
assert r.status_code == 200, r.content
repo_row = Repository.objects.get(pk=r.json()["id"])
bare = repository_path(repo_row)
work = Path({str(work_dir)!r}) / "clone"
subprocess.check_call(["git", "clone", "-q", str(bare), str(work)])
subprocess.check_call(["git", "config", "user.name", "Owner"], cwd=work)
subprocess.check_call(["git", "config", "user.email", "owner@example.test"], cwd=work)

def commit_files(files, msg, branch="main"):
    for rel, txt in files.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    subprocess.check_call(["git", "add", "-A"], cwd=work)
    subprocess.check_call(["git", "commit", "-q", "-m", msg], cwd=work)
    subprocess.check_call(["git", "push", "-q", "origin", f"HEAD:refs/heads/{{branch}}"], cwd=work)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()

base_oid = commit_files({{
    "base_only.txt": "base-content\\n",
    ".github/workflows/m4h.yml": "name: M4 Helper\\non:\\n  workflow_dispatch:\\njobs:\\n  run:\\n    runs-on: ubuntu-latest\\n    steps:\\n      - run: echo ok\\n",
    ".github/actions/nested/action.yml": "name: Nested\\ndescription: Nested uses\\nruns:\\n  using: composite\\n  steps:\\n    - uses: example/lifecycle@7777777777777777777777777777777777777777\\n",
    ".github/actions/greet/action.yml": "name: Greet\\ndescription: Greet locally\\ninputs:\\n  who:\\n    default: world\\noutputs:\\n  msg:\\n    value: ${{{{ steps.say.outputs.msg }}}}\\nruns:\\n  using: composite\\n  steps:\\n    - id: say\\n      shell: bash\\n      run: echo \\"msg=hello-${{{{ inputs.who }}}}\\" >> \\"$GITHUB_OUTPUT\\"\\n",
}}, "base")
subprocess.check_call(["git", "checkout", "-q", "-b", "feature-m4"], cwd=work)
head_oid = commit_files({{"head_only.txt": "head-content\\n"}}, "head", branch="feature-m4")
subprocess.check_call(["git", "checkout", "-q", "main"], cwd=work)
subprocess.check_call(["git", "tag", "-a", "v4.0.0", base_oid, "-m", "v4"], cwd=work)
subprocess.check_call(["git", "push", "-q", "origin", "refs/tags/v4.0.0"], cwd=work)

merged = sources.build_test_merge(repo_row, base_oid, head_oid)
assert merged["ok"], merged
merge_oid = merged["merge_oid"]
sources.pin_source_commit(repo_row, event=None, ref="refs/pull/1/merge", commit_oid=merge_oid, base_oid=base_oid, head_oid=head_oid)

co4_commit = "11d5960a326750d5838078e36cf38b85af677262"
life_commit = "7777777777777777777777777777777777777777"
life_fail_commit = "8888888888888888888888888888888888888888"
bundles.register_bundle(repository="actions/checkout", requested_ref=co4_commit, ref_kind="commit", resolved_commit=co4_commit, archive_bytes=base64.b64decode({b_co4_b64!r}), reviewed_by=owner)
bundles.register_bundle(repository="example/lifecycle", requested_ref=life_commit, ref_kind="commit", resolved_commit=life_commit, archive_bytes=base64.b64decode({b_life_ok_b64!r}), reviewed_by=owner)
bundles.register_bundle(repository="example/lifecycle-failpost", requested_ref=life_fail_commit, ref_kind="commit", resolved_commit=life_fail_commit, archive_bytes=base64.b64decode({b_life_fail_b64!r}), reviewed_by=owner)

wf_ok = '''name: M4 Full E2E
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  e2e:
    runs-on: ubuntu-latest
    env:
      JOB_COLOR: ${{{{ vars.e2e_color }}}}-${{{{ github.event_name }}}}
    steps:
      - uses: actions/checkout@__CO4__
        with:
          persist-credentials: 'true'
          fetch-depth: '0'
      - id: greet
        uses: ./.github/actions/greet
        with:
          who: actions-m4
      - id: life
        uses: example/lifecycle@__LIFE__
      - run: |
          test -f base_only.txt
          echo "GREET=${{{{ steps.greet.outputs.msg }}}}"
          echo "MULTI=${{{{ steps.life.outputs.multi }}}}"
          echo "VARS=${{{{ vars.e2e_color }}}}"
          echo "ENVVARS=$JOB_COLOR"
      - run: |
          node <<'JS'
          // Mirrors the results clients: absolute /twirp/ path against ACTIONS_RESULTS_URL, and
          // fetch, which ignores HTTP_PROXY, so the signed URLs must point at the gateway.
          const crypto = require("crypto");
          const token = process.env.ACTIONS_RUNTIME_TOKEN;
          const [, run, job] = JSON.parse(Buffer.from(token.split(".")[1], "base64url")).scp.split(":");
          const ids = {{workflow_run_backend_id: run, workflow_job_run_backend_id: job}};
          const rpc = async (method, body, service = "ArtifactService") => {{
            const url = new URL("/twirp/github.actions.results.api.v1." + service + "/" + method, process.env.ACTIONS_RESULTS_URL);
            const r = await fetch(url, {{method: "POST", headers: {{"Content-Type": "application/json", Authorization: "Bearer " + token}}, body: JSON.stringify(body)}});
            if (!r.ok) throw new Error(method + " " + r.status + " " + (await r.text()));
            return r.json();
          }};
          (async () => {{
            const zip = Buffer.concat([Buffer.from("PK\x05\x06"), Buffer.alloc(18)]);
            const created = await rpc("CreateArtifact", {{...ids, name: "e2e", version: 4}});
            const origin = new URL(process.env.ACTIONS_RESULTS_URL).origin;
            const put = await fetch(created.signed_upload_url, {{method: "PUT", headers: {{"x-ms-blob-type": "BlockBlob"}}, body: zip}});
            const hash = "sha256:" + crypto.createHash("sha256").update(zip).digest("hex");
            await rpc("FinalizeArtifact", {{...ids, name: "e2e", size: String(zip.length), hash}});
            const listed = await rpc("ListArtifacts", {{...ids, name_filter: {{value: "e2e"}}}});
            const signed = await rpc("GetSignedArtifactURL", {{...ids, name: "e2e"}});
            const head = await fetch(signed.signed_url, {{method: "HEAD"}});
            const got = Buffer.from(await (await fetch(signed.signed_url)).arrayBuffer());
            console.log("ARTIFACT_E2E put=" + put.status + " listed=" + listed.artifacts.length +
              " upload_origin=" + (new URL(created.signed_upload_url).origin === origin) +
              " head=" + head.status + ":" + head.headers.get("content-length") + " same=" + got.equals(zip));
            // A dispatch run has no branch or tag: it may look caches up but not save them.
            const version = crypto.createHash("sha256").update("e2e").digest("hex");
            const miss = await rpc("GetCacheEntryDownloadURL", {{key: "e2e", restore_keys: ["e2"], version}}, "CacheService");
            const save = await rpc("CreateCacheEntry", {{key: "e2e", version}}, "CacheService");
            console.log("CACHE_E2E v2=" + process.env.ACTIONS_CACHE_SERVICE_V2 + " lookup=" + miss.ok + " save=" + save.ok);
          }})().catch((e) => {{ console.log("ARTIFACT_E2E_ERROR=" + e.message); process.exit(1); }});
          JS
'''.replace("__CO4__", co4_commit).replace("__LIFE__", life_commit)
wf_fp = '''name: M4 Fail Post
on:
  workflow_dispatch:
jobs:
  fp:
    runs-on: ubuntu-latest
    steps:
      - run: echo "::stop-commands::resume-tok"
      - uses: example/lifecycle-failpost@__LIFE_FAIL__
'''.replace("__LIFE_FAIL__", life_fail_commit)
wf_nested = '''name: M4 Nested Uses
on:
  workflow_dispatch:
jobs:
  nested:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@__CO4__
      - uses: ./.github/actions/nested
'''.replace("__CO4__", co4_commit)
c_wf = commit_files({{".github/workflows/m4-e2e.yml": wf_ok, ".github/workflows/m4-failpost.yml": wf_fp, ".github/workflows/m4-nested.yml": wf_nested}}, "m4 workflows")

def approve(path, ref):
    resp = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/approve", json.dumps({{"path": path, "ref": ref, "version": "0", "request_id": str(uuid4())}}), content_type="application/json")
    assert resp.status_code == 200, resp.content
    return resp.json()["id"]

pol_m4h = approve(".github/workflows/m4h.yml", merge_oid)
pol_ok = approve(".github/workflows/m4-e2e.yml", c_wf)
pol_fp = approve(".github/workflows/m4-failpost.yml", c_wf)
pol_nested = approve(".github/workflows/m4-nested.yml", c_wf)

pool = workers.enroll_pool(name="linux-m4-live", labels=["ubuntu-latest"], eligible_repos=[repo_row.pk], image_digest="a"*64, enabled=True, egress_policy="gateway_only", max_concurrent_jobs=2, job_timeout_seconds=120, run_timeout_seconds=300)
sup, sup_token = workers.enroll_supervisor(pool, "sup-m4-live", machine_id="machine-m4-01")
enf = {{"cgroup_v2": True, "swap_zero": True, "io_controller": True, "scratch_enforced": True, "effective_limits_verified": True, "gateway_only": True, "pids_max": 256, "memory_mib": 1024, "scratch_mib": 1024}}

# Dispatch merge_oid job & issue active grant for smart-HTTP test
d0 = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/{{pol_m4h}}/dispatch", json.dumps({{"request_id": str(uuid4()), "ref": merge_oid, "inputs": {{}}}}), content_type="application/json")
assert d0.status_code == 200, d0.content
cl0 = workers.poll_and_claim(sup, machine_id="machine-m4-01", scope_id="scope-git-1", image_digest="a"*64, protocol_version=1, enforcement=enf)
p0 = workers.issue_permit(sup, cl0["job"]["claim_id"], message_id="pm-git-1")

# A repository variable reaches the executor through the claimed plan.
v = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/variables/E2E_COLOR", json.dumps({{"request_id": str(uuid4()), "value": "teal", "version": "0"}}), content_type="application/json")
assert v.status_code == 200, v.content

# Dispatch E2E OK and Fail-Post workflows
d_ok = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/{{pol_ok}}/dispatch", json.dumps({{"request_id": str(uuid4()), "ref": c_wf, "inputs": {{}}}}), content_type="application/json")
assert d_ok.status_code == 200, d_ok.content
d_fp = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/{{pol_fp}}/dispatch", json.dumps({{"request_id": str(uuid4()), "ref": c_wf, "inputs": {{}}}}), content_type="application/json")
assert d_fp.status_code == 200, d_fp.content
d_nested = c.post(f"/api/v1/repos/{{repo_row.pk}}/actions/{{pol_nested}}/dispatch", json.dumps({{"request_id": str(uuid4()), "ref": c_wf, "inputs": {{}}}}), content_type="application/json")
assert d_nested.status_code == 200, d_nested.content

print(json.dumps({{
    "repo_id": repo_row.pk,
    "sup_token": sup_token,
    "git_token": p0["grants"]["github_token"],
    "run_ok_id": d_ok.json()["id"],
    "run_fp_id": d_fp.json()["id"],
    "run_nested_id": d_nested.json()["id"],
}}))
"""
            seeded = json.loads(
                subprocess.check_output(
                    [python_bin, "-B", "-c", seed_code], cwd=backend_dir, env=env, text=True
                ).strip().splitlines()[-1]
            )

            server_proc = subprocess.Popen(
                [python_bin, "-B", "manage.py", "serve", "--port", str(port)],
                cwd=backend_dir,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                # Wait for Waitress manifest readiness
                opener = build_opener(ProxyHandler({}))
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        with opener.open(f"{base_url}/api/v1/actions/manifest", timeout=1) as resp:
                            if resp.status == 200:
                                break
                    except Exception:
                        time.sleep(0.1)
                else:
                    raise AssertionError("Waitress server failed to start")

                # A. Real smart-HTTP Git tests (protocol v2, refs/pull/1/merge, hidden ref denial, push denial)
                gh_tok = seeded["git_token"]
                auth_b64 = base64.b64encode(f"x-access-token:{gh_tok}".encode()).decode()
                git_url = f"{base_url}/_actions/git/lab/relay.git"
                clone_dir = tmp_path / "git-client"
                clone_dir.mkdir()
                git_env = {"PATH": os.environ["PATH"], "HOME": str(clone_dir), "GIT_TERMINAL_PROMPT": "0"}

                ls_out = subprocess.check_output(
                    [
                        "git",
                        "-c", f"http.{base_url}/_actions/git/.extraheader=AUTHORIZATION: basic {auth_b64}",
                        "-c", "protocol.version=2",
                        "ls-remote", git_url,
                    ],
                    env=git_env,
                    text=True,
                )
                self.assertIn("refs/pull/1/merge", ls_out)
                self.assertIn("refs/tags/v4.0.0", ls_out)
                self.assertNotIn("refs/git-platform", ls_out)

                work_m = clone_dir / "merge-check"
                work_m.mkdir()
                subprocess.check_call(["git", "init", "-q"], cwd=work_m, env=git_env)
                subprocess.check_call(
                    [
                        "git",
                        "-c", f"http.{base_url}/_actions/git/.extraheader=AUTHORIZATION: basic {auth_b64}",
                        "fetch", "--depth", "1", git_url, "refs/pull/1/merge",
                    ],
                    cwd=work_m,
                    env=git_env,
                )
                subprocess.check_call(["git", "checkout", "-q", "FETCH_HEAD"], cwd=work_m, env=git_env)
                self.assertEqual((work_m / "base_only.txt").read_text(), "base-content\n")
                self.assertEqual((work_m / "head_only.txt").read_text(), "head-content\n")

                push_proc = subprocess.run(
                    [
                        "git",
                        "-c", f"http.{base_url}/_actions/git/.extraheader=AUTHORIZATION: basic {auth_b64}",
                        "push", git_url, "HEAD:refs/heads/forbidden-push",
                    ],
                    cwd=work_m,
                    env=git_env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(push_proc.returncode, 0)

                # B. End-to-end JS checkout + local composite + pre/main/post + masking + annotations
                wclient = worker_client.SupervisorClient(base_url, seeded["sup_token"])
                enf = {
                    "cgroup_v2": True, "swap_zero": True, "io_controller": True,
                    "scratch_enforced": True, "effective_limits_verified": True,
                    "gateway_only": True, "pids_max": 256, "memory_mib": 1024, "scratch_mib": 1024,
                }
                poll1 = wclient.poll(
                    machine_id="machine-m4-01", scope_id="scope-m4-e2e-1",
                    image_digest="a" * 64, protocol_version=1, enforcement=enf,
                )
                self.assertIsNotNone(poll1["job"])
                res1 = worker_executor.execute_claimed_job(
                    wclient,
                    claim_info=poll1["job"],
                    machine_id="machine-m4-01",
                    scope_id="scope-m4-e2e-1",
                    scratch_root=scratch,
                    workspace_factory=IsolatedJobWorkspace,
                )
                if res1["job_status"] != "succeeded":
                    dbg = subprocess.check_output(
                        [
                            python_bin, "-B", "-c",
                            f"import django; django.setup(); from hosting.actions import scheduler; from hosting.models import Repository; "
                            f"r=Repository.objects.get(pk={seeded['repo_id']}); "
                            f"print('\\n'.join(c['content'] for c in scheduler.read_run_logs(r, {seeded['run_ok_id']})['chunks']))",
                        ],
                        cwd=backend_dir, env=env, text=True,
                    )
                    self.fail(f"res1 failed: {res1}\nLOGS:\n{dbg}")
                self.assertEqual(res1["job_status"], "succeeded", res1)

                # C. Failing post hook causes overall job failure (post_step_failed)
                poll2 = wclient.poll(
                    machine_id="machine-m4-01", scope_id="scope-m4-e2e-2",
                    image_digest="a" * 64, protocol_version=1, enforcement=enf,
                )
                self.assertIsNotNone(poll2["job"])
                res2 = worker_executor.execute_claimed_job(
                    wclient,
                    claim_info=poll2["job"],
                    machine_id="machine-m4-01",
                    scope_id="scope-m4-e2e-2",
                    scratch_root=scratch,
                    workspace_factory=IsolatedJobWorkspace,
                )
                self.assertEqual(res2["job_status"], "failed", res2)

                # Only the local composite references the reviewed lifecycle bundle in this job.
                poll3 = wclient.poll(
                    machine_id="machine-m4-01", scope_id="scope-m4-e2e-3",
                    image_digest="a" * 64, protocol_version=1, enforcement=enf,
                )
                self.assertIsNotNone(poll3["job"])
                res3 = worker_executor.execute_claimed_job(
                    wclient,
                    claim_info=poll3["job"],
                    machine_id="machine-m4-01",
                    scope_id="scope-m4-e2e-3",
                    scratch_root=scratch,
                    workspace_factory=IsolatedJobWorkspace,
                )
                self.assertEqual(res3["job_status"], "succeeded", res3)
            finally:
                server_proc.terminate()
                try:
                    server_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
                    server_proc.wait(timeout=5)

            # Verify published logs, masking, post-hook cleanup, and post_step_failed in on-disk DB
            verify_code = f"""
import json
import django
django.setup()
from hosting.actions import scheduler
from hosting.models import ActionRun, Repository
repo = Repository.objects.get(pk={seeded['repo_id']})
logs = scheduler.read_run_logs(repo, {seeded['run_ok_id']})
combined = "\\n".join(c["content"] for c in logs["chunks"])
fp_job = ActionRun.objects.get(pk={seeded['run_fp_id']}).attempts.first().jobs.first()
nested_logs = "\\n".join(c["content"] for c in scheduler.read_run_logs(repo, {seeded['run_nested_id']})["chunks"])
nested_job = ActionRun.objects.get(pk={seeded['run_nested_id']}).attempts.first().jobs.first()
fp_logs = "\\n".join(c["content"] for c in scheduler.read_run_logs(repo, {seeded['run_fp_id']})["chunks"])
print(json.dumps({{"combined": combined, "fp_reason": fp_job.reason, "nested_logs": nested_logs, "nested_status": nested_job.status, "fp_logs": fp_logs}}))
"""
            ver = json.loads(
                subprocess.check_output(
                    [python_bin, "-B", "-c", verify_code], cwd=backend_dir, env=env, text=True
                ).strip().splitlines()[-1]
            )
            combined_logs = ver["combined"]
            self.assertIn("GREET=hello-actions-m4", combined_logs)
            self.assertIn("VARS=teal", combined_logs)
            self.assertIn("ENVVARS=teal-workflow_dispatch", combined_logs)
            # A proxy-unaware client in the confined step uploads and downloads through the gateway.
            self.assertIn(
                "ARTIFACT_E2E put=201 listed=1 upload_origin=true head=200:22 same=true", combined_logs
            )
            self.assertIn("CACHE_E2E v2=True lookup=false save=false", combined_logs)
            self.assertIn("PHASE=pre", combined_logs)
            self.assertIn("PHASE=main state=ready_42", combined_logs)
            self.assertIn("PHASE=post state=done_99 stdout_state=via_stdout", combined_logs)
            # With stop-commands active, the action's stdout save-state is inert for its post hook.
            self.assertIn("PHASE=post state=done_99 stdout_state=none", ver["fp_logs"])
            self.assertIn("POST_CLEANED_CREDENTIALS=true", combined_logs)
            self.assertIn("##[group]Checkout summary", combined_logs)
            self.assertIn("deprecated API call", combined_logs)
            self.assertNotIn("super-secret-inline-99", combined_logs)
            self.assertNotIn("gpact_api_git_", combined_logs)
            self.assertIn("leaked=*** token=***", combined_logs)
            self.assertEqual(ver["fp_reason"], "post_step_failed")
            # Node phases ran in the sandbox: action mounted read-only, no host tree, no routes.
            self.assertIn(
                "SANDBOX action_path=/gp-script/action cwd=/workspace home_visible=false routes=0",
                combined_logs,
            )
            self.assertIn("EXTERNAL_NET=ENETUNREACH", combined_logs)
            # Each line of a multiline mask is masked on its own.
            self.assertNotIn("mline-second", combined_logs)
            self.assertIn("second-line=***", combined_logs)
            self.assertEqual(ver["nested_status"], "succeeded")
            nested_logs = ver["nested_logs"]
            for phase in (
                "PHASE=pre",
                "PHASE=main state=ready_42",
                "PHASE=post state=done_99 stdout_state=via_stdout",
                "POST_CLEANED_CREDENTIALS=true",
            ):
                self.assertEqual(nested_logs.count(phase), 1, phase)
            self.assertLess(nested_logs.index("PHASE=post"), nested_logs.index("POST_CLEANED_CREDENTIALS"))
            self.assertNotIn("super-secret-inline-99", nested_logs)
            self.assertNotIn("gpact_api_git_", nested_logs)
