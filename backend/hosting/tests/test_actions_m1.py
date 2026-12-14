"""M1 Actions tests: manifest, bounded validation, policy approval, admissions, races, and SQL guards."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction

from hosting import membership
from hosting.access import Principal, digest
from hosting.actions import admission as actions_admission
from hosting.actions import validator as actions_validator
from hosting.models import (
    ActionAttempt,
    ActionDefinition,
    ActionPin,
    ActionPolicy,
    ActionRun,
    Audit,
    Issuance,
    Repository,
    Token,
)
from hosting.publication import locked

from .base import git
from .test_landing import LandingCase
from .test_reviews import key

VALID_WORKFLOW = """name: CI
on:
  push:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
      - uses: ./.github/actions/greet
        with:
          who: world
      - uses: actions/upload-artifact@v4
        with:
          name: out
          path: out.txt
"""

LOCAL_ACTION_V1 = """name: Greet
description: Greet someone and write out.txt
inputs:
  who:
    required: true
runs:
  using: composite
  steps:
    - shell: bash
      run: echo "hello ${{ inputs.who }}" > out.txt
"""

LOCAL_ACTION_V2 = """name: Greet
description: Greet someone and write out.txt
inputs:
  who:
    required: true
runs:
  using: composite
  steps:
    - shell: bash
      run: echo "hi ${{ inputs.who }}" > out.txt
"""

NODE_WORKFLOW = """name: Node CI
on:
  push:
jobs:
  run-node:
    runs-on: ubuntu-latest
    steps:
      - uses: ./local
"""

NODE_ACTION_YML = """name: Local Node
description: Run local node script
runs:
  using: node20
  main: index.js
"""

NODE_ACTION_ESCAPING = """name: Escaping Node
description: Escape local action directory
runs:
  using: node20
  main: ../outside.js
"""

CALLER_WORKFLOW = """name: Caller
on:
  push:
jobs:
  call:
    uses: ./.github/workflows/callee.yml
"""

CALLEE_WORKFLOW = """name: Callee
on:
  workflow_call:
jobs:
  work:
    runs-on: ubuntu-latest
    steps:
      - run: echo from callee
"""

UNSUPPORTED_SKIPPED_WORKFLOW = """name: Unsupported skipped
on:
  workflow_dispatch:
jobs:
  runs:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
  never:
    if: ${{ false }}
    runs-on: ubuntu-latest
    services:
      db:
        image: postgres:17
    steps:
      - run: echo never
"""

ALIAS_BOMB_WORKFLOW = """name: Alias bomb
on: push
x-a: &a ["x", "x", "x", "x", "x", "x", "x", "x"]
x-b: &b [*a, *a, *a, *a, *a, *a, *a, *a]
x-c: &c [*b, *b, *b, *b, *b, *b, *b, *b]
x-d: &d [*c, *c, *c, *c, *c, *c, *c, *c]
x-e: &e [*d, *d, *d, *d, *d, *d, *d, *d]
jobs:
  build:
    runs-on: ubuntu-latest
    env:
      BOMB: *e
    steps:
      - run: echo boom
"""


class ActionsM1Case(LandingCase):
    def setUp(self):
        super().setUp()
        self.owner_user = User.objects.get(username="lab")
        self.member_user = User.objects.get(username="alex")
        self.actions_url = self.url + "/actions"
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.work_dir, "clone", str(self.bare), "work")
        self.work = self.work_dir / "work"
        git(self.work, "config", "user.name", "Owner")
        git(self.work, "config", "user.email", "owner@example.test")

    def commit_files(self, files, message="update files", branch="main"):
        for rel, content in files.items():
            target = self.work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                if target.exists() or target.is_symlink():
                    target.unlink()
            elif isinstance(content, tuple) and content[0] == "symlink":
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(content[1], target)
            elif isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", message)
        git(self.work, "push", "origin", f"HEAD:refs/heads/{branch}")
        return git(self.work, "rev-parse", "HEAD").strip()

    def validate_req(self, path, ref="main", client=None):
        return (client or self.owner).post(
            self.actions_url + "/validate",
            json.dumps({"path": path, "ref": ref}),
            content_type="application/json",
        )

    def approve_req(self, path, ref="main", version=0, req_id=None, client=None):
        return (client or self.owner).post(
            self.actions_url + "/approve",
            json.dumps(
                {
                    "path": path,
                    "ref": ref,
                    "version": str(version),
                    "request_id": req_id or key(),
                }
            ),
            content_type="application/json",
        )


class ActionsM1Tests(ActionsM1Case):
    def test_public_manifest_reports_execution_disabled(self):
        resp = self.client.get("/api/v1/actions/manifest")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["schema"], "git-platform/actions-compatibility")
        self.assertEqual(body["schema_version"], 1)
        self.assertFalse(body["execution_enabled"])
        self.assertFalse(body["redistribution_enabled"])
        self.assertEqual(body["worker_runtime"]["language"], "rust")
        by_id = {c["id"]: c["status"] for c in body["capabilities"]}
        self.assertEqual(by_id["validation.static_profile"], "limited")
        self.assertEqual(by_id["policy.owner_approval"], "limited")
        self.assertEqual(by_id["execution.linux_shell"], "unsupported")
        self.assertEqual(by_id["execution.containers_and_services"], "unsupported")
        self.assertEqual(by_id["runners.windows_and_macos"], "unsupported")

    def test_validate_approve_history_fingerprint_and_disable(self):
        c1 = self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add workflow",
        )

        # Preview before any approval
        prev = self.validate_req(".github/workflows/ci.yml", c1)
        self.assertEqual(prev.status_code, 200, prev.content)
        pdata = prev.json()
        self.assertEqual(pdata["status"], "valid")
        self.assertFalse(pdata["executable"])
        self.assertEqual(pdata["source_commit"], c1)
        self.assertEqual(pdata["triggers"], ["push", "workflow_dispatch"])
        self.assertEqual(pdata["runner_pools"], ["ubuntu-latest"])
        self.assertEqual(pdata["max_permissions"], {"contents": "read"})
        self.assertIsNone(pdata["current_policy"])
        self.assertEqual(
            sorted(pdata["changed_pins"]["files_added"]),
            [".github/actions/greet/action.yml", ".github/workflows/ci.yml"],
        )

        # Approve v1 with receipt replay and conflict check
        rid = key()
        app1 = self.approve_req(".github/workflows/ci.yml", "main", 0, req_id=rid)
        self.assertEqual(app1.status_code, 200, app1.content)
        pol1 = app1.json()
        self.assertEqual(pol1["version"], 1)
        self.assertTrue(pol1["enabled"])
        self.assertFalse(pol1["executable"])
        self.assertEqual(pol1["approval_fingerprint"], pdata["approval_fingerprint"])
        self.assertEqual(len(pol1["pins"]), 3)  # 1 local action + 2 reviewed remote pins

        # Replay same request_id returns identical payload without creating a second policy
        replay = self.approve_req(".github/workflows/ci.yml", "main", 0, req_id=rid)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["id"], pol1["id"])
        self.assertEqual(ActionPolicy.objects.filter(repo=self.repo_row).count(), 1)

        # Reusing request_id with different payload conflicts
        conflict = self.approve_req(".github/workflows/ci.yml", "main", 1, req_id=rid)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "request_id_conflict")

        # Unrelated commit C2 preserves the approval fingerprint across commits!
        c2 = self.commit_files({"README.md": "unrelated doc change\n"}, "touch readme")
        prev2 = self.validate_req(".github/workflows/ci.yml", c2).json()
        self.assertEqual(prev2["source_commit"], c2)
        self.assertEqual(prev2["approval_fingerprint"], pol1["approval_fingerprint"])
        self.assertTrue(prev2["current_policy"]["matches_active_approval"])
        self.assertEqual(prev2["changed_pins"]["files_modified"], [])

        # Modifying the local composite action breaks the approval fingerprint!
        c3 = self.commit_files(
            {".github/actions/greet/action.yml": LOCAL_ACTION_V2}, "change local action"
        )
        prev3 = self.validate_req(".github/workflows/ci.yml", c3).json()
        self.assertNotEqual(prev3["approval_fingerprint"], pol1["approval_fingerprint"])
        self.assertFalse(prev3["current_policy"]["matches_active_approval"])
        self.assertEqual(
            prev3["changed_pins"]["files_modified"], [".github/actions/greet/action.yml"]
        )

        # Stale version 0 is refused; version 1 approves v2
        self.assertEqual(
            self.approve_req(".github/workflows/ci.yml", c3, 0).status_code, 409
        )
        pol2 = self.approve_req(".github/workflows/ci.yml", c3, 1).json()
        self.assertEqual(pol2["version"], 2)

        # List, detail, and history routes for members
        listed = self.member.get(self.actions_url).json()["items"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], pol2["id"])
        detail = self.member.get(f"{self.actions_url}/{pol2['id']}").json()
        self.assertEqual(detail["version"], 2)
        hist = self.member.get(f"{self.actions_url}/{pol2['id']}/history").json()["items"]
        self.assertEqual([h["version"] for h in hist], [2, 1])

        # Disable appends version 3 with enabled=False
        dis = self.write(f"{self.actions_url}/{pol2['id']}/disable")
        self.assertEqual(dis["version"], 3)
        self.assertFalse(dis["enabled"])
        self.assertEqual(
            self.owner.post(
                f"{self.actions_url}/{dis['id']}/disable",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            ).status_code,
            409,
        )
        self.assertTrue(
            Audit.objects.filter(repo=self.repo_row, action="Disable Actions policy").exists()
        )

    def test_yaml_extension_and_refusals_for_unsupported_alias_bomb_and_symlinks(self):
        # .yaml extension works
        c_yaml = self.commit_files(
            {
                ".github/workflows/alt.yaml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add .yaml workflow",
        )
        self.assertEqual(
            self.validate_req(".github/workflows/alt.yaml", c_yaml).json()["status"], "valid"
        )

        # Unsupported key on skipped branch returns precise diagnostic and cannot be approved
        c_unsup = self.commit_files(
            {".github/workflows/bad.yml": UNSUPPORTED_SKIPPED_WORKFLOW}, "add unsupported"
        )
        v_unsup = self.validate_req(".github/workflows/bad.yml", c_unsup).json()
        self.assertEqual(v_unsup["status"], "unsupported")
        self.assertFalse(v_unsup["executable"])
        self.assertTrue(any(d["capability"] == "job.services" for d in v_unsup["diagnostics"]))
        self.assertEqual(self.approve_req(".github/workflows/bad.yml", c_unsup, 0).status_code, 400)
        self.assertEqual(ActionPolicy.objects.filter(repo=self.repo_row, path=".github/workflows/bad.yml").count(), 0)

        # Oversized alias expansion is refused, then owner fixes it and approves v1
        c_bomb = self.commit_files(
            {".github/workflows/bomb.yml": ALIAS_BOMB_WORKFLOW}, "add alias bomb"
        )
        v_bomb = self.validate_req(".github/workflows/bomb.yml", c_bomb).json()
        self.assertEqual(v_bomb["status"], "invalid")
        self.assertEqual(self.approve_req(".github/workflows/bomb.yml", c_bomb, 0).status_code, 400)

        c_fixed = self.commit_files(
            {".github/workflows/bomb.yml": VALID_WORKFLOW}, "fix alias bomb"
        )
        fixed_pol = self.approve_req(".github/workflows/bomb.yml", c_fixed, 0)
        self.assertEqual(fixed_pol.status_code, 200)
        self.assertEqual(fixed_pol.json()["version"], 1)

        # Symlinked workflow is refused as invalid
        c_sym = self.commit_files(
            {".github/workflows/sym.yml": ("symlink", "/etc/passwd")}, "add symlink"
        )
        v_sym = self.validate_req(".github/workflows/sym.yml", c_sym).json()
        self.assertEqual(v_sym["status"], "invalid")
        self.assertEqual(self.approve_req(".github/workflows/sym.yml", c_sym, 0).status_code, 400)

    def test_only_unrestricted_owner_can_approve_or_disable(self):
        self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add workflow",
        )
        # Collaborator (writer) and visitor are forbidden
        self.assertEqual(
            self.validate_req(".github/workflows/ci.yml", "main", client=self.member).status_code,
            403,
        )
        self.assertEqual(
            self.approve_req(".github/workflows/ci.yml", "main", 0, client=self.member).status_code,
            403,
        )
        self.assertIn(
            self.approve_req(".github/workflows/ci.yml", "main", 0, client=self.client).status_code,
            (401, 403),
        )

        # Owner's repo-scoped write token is ALSO forbidden (must be unrestricted!)
        raw_scoped = "A" * 43
        issuance = Issuance.objects.create(user=self.owner_user, identifier=uuid.uuid4())
        Token.objects.create(
            user=self.owner_user,
            digest=digest(raw_scoped),
            scope=Token.Scope.WRITE,
            repo=self.repo_row,
            issuance=issuance,
        )
        scoped_resp = self.client.post(
            self.actions_url + "/approve",
            json.dumps(
                {
                    "path": ".github/workflows/ci.yml",
                    "ref": "main",
                    "version": "0",
                    "request_id": key(),
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw_scoped}",
        )
        self.assertEqual(scoped_resp.status_code, 403)

    def test_admissions_persist_failures_and_invalidate_on_grant_disable_and_revocation(self):
        c1 = self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
                ".github/workflows/bad.yml": UNSUPPORTED_SKIPPED_WORKFLOW,
            },
            "add workflows",
        )
        pol = self.approve_req(".github/workflows/ci.yml", c1, 0).json()

        # Issue a manual push token for self.member_user
        raw_tok = "B" * 43
        tok_issuance = Issuance.objects.create(user=self.member_user, identifier=uuid.uuid4())
        tok = Token.objects.create(
            user=self.member_user,
            digest=digest(raw_tok),
            scope=Token.Scope.WRITE,
            repo=self.repo_row,
            issuance=tok_issuance,
        )
        manual_principal = Principal(self.member_user, token=tok)

        with locked(self.repo_row) as work:
            val_ok = actions_validator.validate_at_commit(work, c1, ".github/workflows/ci.yml")
            val_bad = actions_validator.validate_at_commit(work, c1, ".github/workflows/bad.yml")

        # 1. Failed validation persists as rejected ActionAttempt before scheduling
        with transaction.atomic():
            bad_attempt = actions_admission.admit(
                self.repo_row,
                manual_principal,
                event_key="evt:bad:1",
                event_name="workflow_dispatch",
                path=".github/workflows/bad.yml",
                source_commit=c1,
                validated=val_bad,
                trigger_kind="manual",
            )
        self.assertEqual(bad_attempt.status, "rejected")
        self.assertEqual(bad_attempt.reason, "validation_unsupported")
        self.assertTrue(bad_attempt.diagnostics)

        # 2. Valid approved workflow persists as pending (execution_disabled_m1), rerun increments attempt
        with transaction.atomic():
            a1 = actions_admission.admit(
                self.repo_row,
                manual_principal,
                event_key="evt:ok:1",
                event_name="workflow_dispatch",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="manual",
                inputs={"branch": "main"},
            )
            a2 = actions_admission.admit(
                self.repo_row,
                manual_principal,
                event_key="evt:ok:1",
                event_name="workflow_dispatch",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="manual",
                inputs={"branch": "main"},
            )
        self.assertEqual(a1.status, "pending")
        self.assertEqual(a1.reason, "execution_disabled_m1")
        self.assertEqual((a1.attempt_number, a2.attempt_number), (1, 2))
        self.assertGreater(a2.admission_id, a1.admission_id)
        self.assertEqual(a1.run_id, a2.run_id)

        # 3. Revoking the manual token invalidates a1 on revalidate_attempt
        tok.delete()
        self.assertFalse(actions_admission.revalidate_attempt(a1))
        a1.refresh_from_db()
        self.assertEqual(a1.status, "invalidated")
        self.assertEqual(a1.reason, "credential_revoked")

        # 4. Automatic admission binds active owner; changing repository grant invalidates pending attempts
        with transaction.atomic():
            auto_a = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:push:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        self.assertEqual(auto_a.status, "pending")
        with transaction.atomic():
            membership.grant(self.repo_row, self.owner_user, self.member_user.username, "reader")
        auto_a.refresh_from_db()
        self.assertEqual(auto_a.status, "invalidated")
        self.assertEqual(auto_a.reason, "grant_changed")

        # 5. Disabling the policy invalidates pending attempts
        with transaction.atomic():
            auto_b = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:push:2",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        self.write(f"{self.actions_url}/{pol['id']}/disable")
        auto_b.refresh_from_db()
        self.assertEqual(auto_b.status, "invalidated")
        self.assertEqual(auto_b.reason, "policy_disabled")

    def test_direct_sqlite_triggers_reject_invalid_mutations(self):
        c1 = self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add workflow",
        )
        pol = self.approve_req(".github/workflows/ci.yml", c1, 0).json()
        defn = ActionDefinition.objects.get(repo=self.repo_row)
        pin = ActionPin.objects.filter(definition=defn).first()

        # Immutability: UPDATE and DELETE are blocked by SQLite triggers
        for sql, params in (
            ("UPDATE hosting_actiondefinition SET source_commit=? WHERE id=?", ("0" * 40, defn.pk)),
            ("DELETE FROM hosting_actiondefinition WHERE id=?", (defn.pk,)),
            ("UPDATE hosting_actionpin SET resolved_ref='evil' WHERE id=?", (pin.pk,)),
            ("DELETE FROM hosting_actionpin WHERE id=?", (pin.pk,)),
            ("UPDATE hosting_actionpolicy SET enabled=0 WHERE id=?", (pol["id"],)),
            ("DELETE FROM hosting_actionpolicy WHERE id=?", (pol["id"],)),
        ):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql, params)

        # Non-owner policy insert is rejected by action_policy_append trigger
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(
                    """INSERT INTO hosting_actionpolicy
                       (repo_id, path, version, enabled, definition_id, approval_fingerprint,
                        triggers, runner_pools, max_permissions, author_id, created_at)
                       VALUES (?, ?, 2, 1, ?, ?, '["push"]', '["ubuntu-latest"]', '{}', ?, CURRENT_TIMESTAMP)""",
                    (self.repo_row.pk, defn.path, defn.pk, defn.approval_fingerprint, self.member_user.pk),
                )

        # Invalid ActionAttempt transition to 'running' is blocked by action_attempt_transition
        with locked(self.repo_row) as work:
            val_ok = actions_validator.validate_at_commit(work, c1, ".github/workflows/ci.yml")
        with transaction.atomic():
            attempt = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:sql:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(
                    "UPDATE hosting_actionattempt SET status='running' WHERE id=?",
                    (attempt.pk,),
                )

        # Cross-workflow policy binding on ActionAttempt is rejected by action_attempt_append
        other_run = ActionRun.objects.create(
            repo=self.repo_row,
            number=2,
            event_key="evt:other:1",
            event_name="push",
            path=".github/workflows/other.yml",
            source_commit=c1,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(
                    """INSERT INTO hosting_actionattempt
                       (run_id, repo_id, attempt_number, admission_id, actor_id, original_owner_id,
                        trigger_kind, policy_id, policy_version, visibility_version, mode_version,
                        engine_revision, inputs, graph_digest, status, reason, diagnostics, created_at)
                       VALUES (?, ?, 1, 2, ?, ?, 'automatic', ?, 1, ?, ?, 'm1', '{}', '', 'pending',
                               'execution_disabled_m1', '[]', CURRENT_TIMESTAMP)""",
                    (
                        other_run.pk,
                        self.repo_row.pk,
                        self.owner_user.pk,
                        self.owner_user.pk,
                        pol["id"],
                        self.repo_row.visibility_version,
                        self.repo_row.mode_record.version,
                    ),
                )

    def test_local_node_action_code_change_symlink_and_entry_escape(self):
        c1 = self.commit_files(
            {
                ".github/workflows/node.yml": NODE_WORKFLOW,
                "local/action.yml": NODE_ACTION_YML,
                "local/index.js": "console.log('v1');\n",
            },
            "add local node action",
        )
        pol1 = self.approve_req(".github/workflows/node.yml", c1, 0)
        self.assertEqual(pol1.status_code, 200, pol1.content)
        fp1 = pol1.json()["approval_fingerprint"]

        # Unrelated file change preserves approval
        c2 = self.commit_files({"README.md": "docs\n"}, "unrelated readme")
        p2 = self.validate_req(".github/workflows/node.yml", c2).json()
        self.assertEqual(p2["approval_fingerprint"], fp1)
        self.assertTrue(p2["current_policy"]["matches_active_approval"])

        # Changing ONLY local/index.js invalidates the approval fingerprint and rejects admission
        c3 = self.commit_files({"local/index.js": "console.log('v2');\n"}, "modify node code")
        p3 = self.validate_req(".github/workflows/node.yml", c3).json()
        self.assertEqual(p3["status"], "valid")
        self.assertNotEqual(p3["approval_fingerprint"], fp1)
        self.assertFalse(p3["current_policy"]["matches_active_approval"])
        self.assertEqual(p3["changed_pins"]["files_modified"], ["local/action.yml"])

        with locked(self.repo_row) as work:
            val_c3 = actions_validator.validate_at_commit(work, c3, ".github/workflows/node.yml")
        with transaction.atomic():
            rej = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:node:c3",
                event_name="push",
                path=".github/workflows/node.yml",
                source_commit=c3,
                validated=val_c3,
                trigger_kind="automatic",
            )
        self.assertEqual(rej.status, "rejected")
        self.assertEqual(rej.reason, "approval_fingerprint_mismatch")

        # Symlink inside local action directory is refused as invalid
        c4 = self.commit_files({"local/escape.js": ("symlink", "../README.md")}, "symlink in action")
        p4 = self.validate_req(".github/workflows/node.yml", c4).json()
        self.assertEqual(p4["status"], "invalid")
        self.assertTrue(any(d["code"] == "action_tree_symlink" for d in p4["diagnostics"]))

        # Entry point escaping local action directory is refused as invalid
        c5 = self.commit_files(
            {
                "local/escape.js": None,
                "local/action.yml": NODE_ACTION_ESCAPING,
            },
            "escape main entry",
        )
        p5 = self.validate_req(".github/workflows/node.yml", c5).json()
        self.assertEqual(p5["status"], "invalid")
        self.assertTrue(any(d["code"] == "action_entry_escape" for d in p5["diagnostics"]))

        # Local Node action placed beneath .github/workflows/ is still classified as local_action
        # and has its full Git tree hashed so changing its index.js breaks approval!
        sub_wf = """name: Sub Node CI
on:
  push:
jobs:
  run-sub:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/workflows/helper-action
"""
        c6 = self.commit_files(
            {
                ".github/workflows/subnode.yml": sub_wf,
                ".github/workflows/helper-action/action.yml": NODE_ACTION_YML,
                ".github/workflows/helper-action/index.js": "console.log('sub-v1');\n",
            },
            "add local action under .github/workflows/",
        )
        pol_sub = self.approve_req(".github/workflows/subnode.yml", c6, 0)
        self.assertEqual(pol_sub.status_code, 200, pol_sub.content)
        fp_sub1 = pol_sub.json()["approval_fingerprint"]

        c7 = self.commit_files(
            {".github/workflows/helper-action/index.js": "console.log('sub-v2');\n"},
            "modify helper-action index.js",
        )
        p7 = self.validate_req(".github/workflows/subnode.yml", c7).json()
        self.assertEqual(p7["status"], "valid")
        self.assertNotEqual(p7["approval_fingerprint"], fp_sub1)
        self.assertFalse(p7["current_policy"]["matches_active_approval"])
        self.assertEqual(
            p7["changed_pins"]["files_modified"], [".github/workflows/helper-action/action.yml"]
        )

    def test_staged_deployment_validator_closure_loads_cleanly(self):
        """Verify the exact file list copied by Dockerfile and start.sh loads and validates."""
        import shutil

        repo_root = actions_validator.REPO_ROOT
        with tempfile.TemporaryDirectory() as stage_raw:
            stage = Path(stage_raw)
            val_dir = stage / "tests" / "actions" / "validation"
            val_dir.mkdir(parents=True)
            for name in (
                "package.json",
                "package-lock.json",
                "preview.mjs",
                "validate.mjs",
                "graph.mjs",
                "document.mjs",
                "profile.mjs",
                "yaml.mjs",
            ):
                shutil.copy2(repo_root / "tests" / "actions" / "validation" / name, val_dir / name)
            os.symlink(
                repo_root / "tests" / "actions" / "validation" / "node_modules",
                val_dir / "node_modules",
            )
            harness_dir = stage / "tests" / "actions" / "spike" / "harness"
            harness_dir.mkdir(parents=True)
            shutil.copy2(
                repo_root / "tests" / "actions" / "spike" / "harness" / "admission.mjs",
                harness_dir / "admission.mjs",
            )
            c1 = self.commit_files(
                {
                    ".github/workflows/ci.yml": VALID_WORKFLOW,
                    ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
                },
                "add workflow for staged closure test",
            )
            with self.settings(ACTIONS_VALIDATOR_SCRIPT=val_dir / "preview.mjs"):
                resp = self.validate_req(".github/workflows/ci.yml", c1)
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(resp.json()["status"], "valid")

    def test_reusable_workflow_aggregates_runner_pools_and_ignores_unrelated_github_files(self):
        # Include 140 unrelated .github files and 140 unrelated symlinks alongside a reusable workflow
        files = {
            ".github/workflows/caller.yml": CALLER_WORKFLOW,
            ".github/workflows/callee.yml": CALLEE_WORKFLOW,
        }
        for i in range(140):
            files[f".github/ISSUE_TEMPLATE/item_{i:03d}.md"] = f"# Template {i}\n"
            files[f".github/links/link_{i:03d}"] = ("symlink", "../README.md")
        c1 = self.commit_files(files, "add caller, callee, and unrelated .github clutter")

        prev = self.validate_req(".github/workflows/caller.yml", c1)
        self.assertEqual(prev.status_code, 200, prev.content)
        pdata = prev.json()
        self.assertEqual(pdata["status"], "valid")
        self.assertEqual(pdata["runner_pools"], ["ubuntu-latest"])
        self.assertEqual(
            [(j["file"], j["id"], j["runs_on"]) for j in pdata["jobs"]],
            [
                (".github/workflows/callee.yml", "work", "ubuntu-latest"),
                (".github/workflows/caller.yml", "call", None),
            ],
        )
        pol = self.approve_req(".github/workflows/caller.yml", c1, 0)
        self.assertEqual(pol.status_code, 200, pol.content)
        self.assertEqual(pol.json()["runner_pools"], ["ubuntu-latest"])

    def test_revalidation_reloads_stale_objects_and_mode_visibility_invalidates(self):
        c1 = self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add workflow",
        )
        self.approve_req(".github/workflows/ci.yml", c1, 0)
        with locked(self.repo_row) as work:
            val_ok = actions_validator.validate_at_commit(work, c1, ".github/workflows/ci.yml")

        # 1. Stale in-memory attempt invalidated by superseding policy (same fingerprint) must return False
        with transaction.atomic():
            stale_a = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:stale:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        self.assertEqual(stale_a.status, "pending")
        pol2 = self.approve_req(".github/workflows/ci.yml", c1, 1)
        self.assertEqual(pol2.status_code, 200)
        # stale_a in memory still says status="pending", but DB already invalidated it as policy_superseded
        self.assertEqual(stale_a.status, "pending")
        self.assertFalse(actions_admission.revalidate_attempt(stale_a))
        self.assertEqual(stale_a.status, "invalidated")
        self.assertEqual(stale_a.reason, "policy_superseded")

        # 2. Visibility/mode change via RepositoryMode/Repository SQLite triggers invalidates pending attempt
        with transaction.atomic():
            vis_a = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:vis:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        self.assertEqual(vis_a.status, "pending")
        with transaction.atomic():
            self.repo_row.visibility = Repository.Visibility.PUBLIC
            self.repo_row.save(update_fields=["visibility"])
        self.assertFalse(actions_admission.revalidate_attempt(vis_a))
        vis_a.refresh_from_db()
        self.assertEqual(vis_a.status, "invalidated")
        self.assertEqual(vis_a.reason, "visibility_changed")

        # 3. Mode-only update (bumping RepositoryMode.version) invalidates pending attempt
        self.repo_row.refresh_from_db()
        with transaction.atomic():
            mode_a = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:mode:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        with transaction.atomic():
            mode = self.repo_row.mode_record
            mode.version += 1
            mode.save(update_fields=["version"])
        self.assertFalse(actions_admission.revalidate_attempt(mode_a))
        mode_a.refresh_from_db()
        self.assertEqual(mode_a.status, "invalidated")
        self.assertEqual(mode_a.reason, "mode_changed")

        # 4. Owner deactivation detected even when attempt/repo/owner are stale in memory
        self.repo_row.refresh_from_db()
        with transaction.atomic():
            owner_a = actions_admission.admit(
                self.repo_row,
                Principal(self.owner_user),
                event_key="evt:owner:1",
                event_name="push",
                path=".github/workflows/ci.yml",
                source_commit=c1,
                validated=val_ok,
                trigger_kind="automatic",
            )
        User.objects.filter(pk=self.owner_user.pk).update(is_active=False)
        self.assertFalse(actions_admission.revalidate_attempt(owner_a))
        owner_a.refresh_from_db()
        self.assertEqual(owner_a.status, "invalidated")
        self.assertEqual(owner_a.reason, "owner_inactive")
        User.objects.filter(pk=self.owner_user.pk).update(is_active=True)

    def test_visibility_change_between_snapshots_aborts_approval(self):
        c1 = self.commit_files(
            {
                ".github/workflows/ci.yml": VALID_WORKFLOW,
                ".github/actions/greet/action.yml": LOCAL_ACTION_V1,
            },
            "add workflow",
        )
        orig_validate = actions_validator.validate_at_commit

        def mutate_visibility(work, ref, path):
            res = orig_validate(work, ref, path)
            with transaction.atomic():
                Repository.objects.filter(pk=self.repo_row.pk).update(
                    visibility=Repository.Visibility.PUBLIC,
                    visibility_version=self.repo_row.visibility_version + 1,
                )
            return res

        with patch.object(actions_validator, "validate_at_commit", side_effect=mutate_visibility):
            resp = self.approve_req(".github/workflows/ci.yml", c1, 0)
        self.assertEqual(resp.status_code, 503, resp.content)
        self.assertEqual(ActionPolicy.objects.filter(repo=self.repo_row).count(), 0)


class ActionsSQLiteRaceTests(unittest.TestCase):
    """Real multi-threaded HTTP + on-disk SQLite race tests for conflicting approvals and duplicate receipts."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backend_dir = Path(__file__).resolve().parents[2]
        self.env = {**os.environ, "GIT_PLATFORM_DATA": str(self.root)}
        self.http = build_opener(ProxyHandler({}))
        self._manage("migrate", "--noinput")
        self._manage("create_user", "raceowner", "--password-stdin", stdin="owner-password-123\n")
        self.token = self._manage("issue_token", "raceowner")
        self._start_server()

        code, repo = self._post("/api/v1/repos", {"name": "race-repo"})
        self.assertEqual(code, 200, repo)
        self.repo_id = repo["id"]
        self.actions_url = f"/api/v1/repos/{self.repo_id}/actions"

        work_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(work_parent, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "work")
        work = work_parent / "work"
        git(work, "config", "user.name", "Owner")
        git(work, "config", "user.email", "owner@example.test")
        (work / ".github/workflows").mkdir(parents=True)
        (work / ".github/actions/greet").mkdir(parents=True)
        (work / ".github/workflows/ci.yml").write_text(VALID_WORKFLOW)
        (work / ".github/actions/greet/action.yml").write_text(LOCAL_ACTION_V1)
        git(work, "add", "-A")
        git(work, "commit", "-m", "initial")
        git(work, "push", "origin", "HEAD:refs/heads/main")

    def _manage(self, *args, stdin=None):
        result = subprocess.run(
            [sys.executable, str(self.backend_dir / "manage.py"), *args],
            cwd=self.backend_dir,
            env=self.env,
            input=stdin,
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        )
        return result.stdout.strip()

    def _start_server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.server = subprocess.Popen(
            [sys.executable, str(self.backend_dir / "manage.py"), "serve", "--port", str(port)],
            cwd=self.backend_dir,
            env=self.env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._stop_server)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.server.poll() is None:
            try:
                with self.http.open(self.origin + "/api/v1/actions/manifest", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except URLError:
                time.sleep(0.05)
        self.fail("Loopback server did not start")

    def _stop_server(self):
        if self.server.poll() is None:
            os.killpg(self.server.pid, signal.SIGTERM)
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.server.pid, signal.SIGKILL)
                self.server.wait(timeout=5)

    def _post(self, path, payload):
        req = Request(
            self.origin + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with self.http.open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _get(self, path):
        req = Request(
            self.origin + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with self.http.open(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_concurrent_conflicting_approvals_and_duplicate_receipts(self):
        barrier = threading.Barrier(2)
        results = []

        def worker(version, req_id):
            barrier.wait(timeout=5)
            results.append(
                self._post(
                    self.actions_url + "/approve",
                    {
                        "path": ".github/workflows/ci.yml",
                        "ref": "main",
                        "version": str(version),
                        "request_id": req_id,
                    },
                )
            )

        # Case 1: two distinct request_ids racing on version 0 -> one 200, one 409
        t1 = threading.Thread(target=worker, args=(0, key()))
        t2 = threading.Thread(target=worker, args=(0, key()))
        t1.start()
        t2.start()
        t1.join(30)
        t2.join(30)
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        winner = next(body for code, body in results if code == 200)
        code, hist = self._get(f"{self.actions_url}/{winner['id']}/history")
        self.assertEqual(code, 200)
        self.assertEqual([h["version"] for h in hist["items"]], [1])

        # Case 2: duplicate receipt racing on version 1 -> both return 200 with identical policy id
        results.clear()
        same_id = key()
        t3 = threading.Thread(target=worker, args=(1, same_id))
        t4 = threading.Thread(target=worker, args=(1, same_id))
        t3.start()
        t4.start()
        t3.join(30)
        t4.join(30)
        self.assertEqual([code for code, _ in results], [200, 200], results)
        self.assertEqual(results[0][1]["id"], results[1][1]["id"])
        code, hist2 = self._get(f"{self.actions_url}/{results[0][1]['id']}/history")
        self.assertEqual(code, 200)
        self.assertEqual([h["version"] for h in hist2["items"]], [2, 1])

    def test_concurrent_visibility_change_and_approval_race(self):
        barrier = threading.Barrier(2)
        outcomes = {}

        def approve_worker():
            barrier.wait(timeout=5)
            outcomes["approve"] = self._post(
                self.actions_url + "/approve",
                {
                    "path": ".github/workflows/ci.yml",
                    "ref": "main",
                    "version": "0",
                    "request_id": key(),
                },
            )

        def visibility_worker():
            barrier.wait(timeout=5)
            outcomes["visibility"] = self._post(
                f"/api/v1/repos/{self.repo_id}/visibility",
                {
                    "visibility": "public",
                    "confirm": "raceowner/race-repo",
                    "request_id": key(),
                },
            )

        t1 = threading.Thread(target=approve_worker)
        t2 = threading.Thread(target=visibility_worker)
        t1.start()
        t2.start()
        t1.join(30)
        t2.join(30)

        self.assertEqual(outcomes["visibility"][0], 200, outcomes)
        self.assertIn(outcomes["approve"][0], (200, 503), outcomes)
        code, listed = self._get(self.actions_url)
        self.assertEqual(code, 200)
        expected_count = 1 if outcomes["approve"][0] == 200 else 0
        self.assertEqual(len(listed["items"]), expected_count, (outcomes, listed))
