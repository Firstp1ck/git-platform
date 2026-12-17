"""Canonical versioned capability manifest for GitHub Actions compatibility.

Every runtime execution capability starts explicitly unsupported in M1.
Static validation and M0 spike evidence are reported separately without
claiming that workflow execution or third-party redistribution is enabled.
"""

from django.conf import settings

SCHEMA = "git-platform/actions-compatibility"
SCHEMA_VERSION = 1
MANIFEST_VERSION = "m8-10"
ENGINE_REVISION = "m4-rust-worker-v1"
PARSER_PACKAGES = {
    "@actions/workflow-parser": "0.3.62",
    "@actions/expressions": "0.3.62",
    "yaml": "2.9.1",
}

REVIEWED_ACTION_PINS = (
    {
        "ref": "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        "repository": "actions/checkout",
        "tag": "v4.4.0",
        "commit": "11d5960a326750d5838078e36cf38b85af677262",
        "license": "MIT",
        "status": "unsupported",
        "note": "Pinned for static validation and M0 Linux spike only; execution disabled in M1.",
    },
    {
        "ref": "actions/upload-artifact@v4",
        "repository": "actions/upload-artifact",
        "tag": "v4.6.2",
        "commit": "ea165f8d65b6e75b540449e92b4886f43607fa02",
        "license": "MIT",
        "status": "unsupported",
        "note": "Pinned for static validation and M0 Linux spike only; execution disabled in M1.",
    },
    {
        "ref": "actions/download-artifact@v5",
        "repository": "actions/download-artifact",
        "tag": "v5.0.0",
        "commit": "634f93cb2916e3fdff6788551b99b062d0335ce0",
        "license": "MIT",
        "status": "unsupported",
        "note": "Pinned for static validation and M0 Linux spike only; execution disabled in M1.",
    },
    {
        "ref": "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830",
        "repository": "actions/cache",
        "tag": "v4.3.0",
        "commit": "0057852bfaa89a56745cba8c7296529d2fc39830",
        "license": "MIT",
        "status": "unsupported",
        "note": "Pinned for static validation and M0 Linux spike only; execution disabled in M1.",
    },
)

CAPABILITIES = (
    {
        "id": "validation.static_profile",
        "area": "workflow_syntax",
        "status": "limited",
        "conditions": (
            "Static YAML, expression, and local dependency-graph validation under bounded "
            "file/byte/depth/alias limits. Executable is always false."
        ),
        "evidence": "tests/actions/validation (200 offline tests) and M1 API suite",
        "target_milestone": "M1",
    },
    {
        "id": "policy.owner_approval",
        "area": "definitions_and_policy",
        "status": "limited",
        "conditions": (
            "Unrestricted repository owners can validate, preview, approve, list, inspect "
            "history, and disable workflow policies bound by content fingerprint."
        ),
        "evidence": "backend/hosting/tests/test_actions_m1.py",
        "target_milestone": "M1",
    },
    {
        "id": "execution.linux_shell",
        "area": "runners_and_execution",
        "status": "limited",
        "conditions": (
            "Linux shell jobs via an enrolled supervisor "
            "with cgroup v2 limits, kernel network denial, single-use permits, verified "
            "teardown, and delayed log publication. Disabled by default until "
            "GIT_PLATFORM_ACTIONS_ENABLED=1 and an eligible pool is enrolled."
        ),
        "evidence": "backend/hosting/tests/test_actions_m2.py and trial3-rust-2026-12-14.md",
        "target_milestone": "M2",
    },
    {
        "id": "events.git_and_lifecycle",
        "area": "events",
        "status": "limited",
        "conditions": (
            "Durable pre/post-receive ref capture, SQL-native PR/issue/review/release/"
            "discussion/mirror/Hybrid-public events, ordered glob and bounded diff filters, "
            "5-field IANA cron schedules (min 5-minute interval), and merge_group for queue "
            "checks. pull_request_target is held; private space events are excluded."
        ),
        "evidence": "backend/hosting/tests/test_actions_m3.py",
        "target_milestone": "M3",
    },
    {
        "id": "actions.js_and_composite_runtime",
        "area": "actions_and_apis",
        "status": "limited",
        "conditions": (
            "Reviewed local and mirrored JS (node20/node24) and composite actions with "
            "pre/main/post lifecycle, post-checkout local tree digest verification, scoped "
            "smart-HTTP Git checkout, short-lived GITHUB_TOKEN/transfer grants, and bounded "
            "local REST/GraphQL APIs. Hardcoded external GitHub hosts are blocked by default."
        ),
        "evidence": "backend/hosting/tests/test_actions_m4.py",
        "target_milestone": "M4",
    },
    {
        "id": "graph.jobs_and_matrix",
        "area": "graph_and_containers",
        "status": "limited",
        "conditions": (
            "Multi-job graphs with needs, job-level if, job outputs, continue-on-error, and "
            "static or dynamic matrices with include/exclude, fail-fast, and max-parallel. "
            "At most 256 jobs per workflow, 256 cells per matrix, and 512 jobs per run attempt; "
            "job outputs are capped at 960 KiB JSON-encoded and dropped when they would reveal a "
            "masked value, and a job whose needs context exceeds 1 MiB fails. "
            "A rerun runs the whole graph, selected jobs, or the failed jobs, and their dependents; "
            "other finished jobs are reused with their outputs."
        ),
        "evidence": "backend/hosting/tests/test_actions_m5.py",
        "target_milestone": "M5",
    },
    {
        "id": "graph.concurrency",
        "area": "graph_and_containers",
        "status": "limited",
        "conditions": (
            "Workflow- and job-level concurrency groups per repository, compared case-insensitively, "
            "with cancel-in-progress and queue: single or max. A group name has at most 400 "
            "characters, a max queue holds at most 100 pending entries, and an entry pending for "
            "6 hours is cancelled, as is a job that joins its own run's workflow group. Groups on "
            "reusable workflow call jobs are not yet supported."
        ),
        "evidence": "backend/hosting/tests/test_actions_m5_concurrency.py",
        "target_milestone": "M5",
    },
    {
        "id": "graph.reusable_workflows",
        "area": "graph_and_containers",
        "status": "limited",
        "conditions": (
            "Local reusable workflows (./.github/workflows/… at the run's commit) with typed with: "
            "inputs and workflow_call outputs, nested up to 10 levels. Called jobs run in the "
            "caller's run as 'caller / job', counted against the 256-job limit together with the "
            "calls. A called job's token permissions are capped by the calling job's permissions "
            "instead of being refused when they ask for more. A call's evaluated outputs are capped "
            "at 1 MiB. A call passes secrets with secrets: inherit or a mapping of exact secrets.NAME "
            "values, checked against the called workflow's declared secrets. Remote reusable "
            "workflows, matrices on call jobs and workflow-level concurrency in a called workflow are "
            "not yet supported."
        ),
        "evidence": (
            "backend/hosting/tests/test_actions_m5_calls.py, backend/hosting/tests/test_actions_m7_secret_delivery.py, "
            "tests/actions/validation/checked-graph.test.mjs"
        ),
        "target_milestone": "M5",
    },
    {
        "id": "execution.containers_and_services",
        "area": "graph_and_containers",
        "status": "unsupported",
        "conditions": "Deferred from M0 to M2/M5 admission work per owner decision.",
        "evidence": None,
        "target_milestone": "M5",
    },
    {
        "id": "transfers.artifacts_and_cache",
        "area": "artifacts_and_cache",
        "status": "unsupported",
        "conditions": "Protocol v4/v5 artifacts and v2 cache verified against local double in M0; the server implements the artifact service at versions 4 and 7 (raw single files with their media types) and the cache v2 service, their signed transfers and cross-run artifact reads through the REST API with protocol tests, but the original actions have not run against them in a guest.",
        "evidence": "tests/actions/spike/evidence/worker_integration/trial3-rust-2026-12-14.md",
        "target_milestone": "M6",
    },
    {
        "id": "contexts.repository_variables",
        "area": "secrets_and_deployments",
        "status": "limited",
        "conditions": "Repository variables in the vars context, managed by administrators through the API, with GitHub's name rules and limits: 48 KiB per value, 500 per repository, 256 KiB per run. Each attempt reads the values current when it starts. Environment variables override them in jobs that name the environment (see deployments.protected_environments). Owner-level variables are not available.",
        "evidence": None,
        "target_milestone": "M7",
    },
    {
        "id": "deployments.protected_environments",
        "area": "secrets_and_deployments",
        "status": "limited",
        "conditions": (
            "A job naming a literal environment waits until the environment's rules admit it: up to "
            "6 required reviewers (one approval suffices, and the person who started the run cannot "
            "approve it), a wait timer of up to 43,200 minutes, and branch policies (all, protected "
            "branches, or selected branch: and tag: patterns). Administrators manage environments "
            "through the API; there is no administrator override. Approvals expire after 30 days, "
            "and a change to the environment fails the jobs waiting on it. Environments must exist "
            "before a run names them. Environment variables (at most 100 and 256 KiB per environment) "
            "override repository variables in the job's env and steps; each variable write counts as "
            "a change to the environment. Each such job records a deployment with its commit, ref, "
            "actor, reviewer and environment version, and a status history derived from the gate "
            "and the job; `deployment: false` skips the record. `url` is evaluated after the steps "
            "and kept if it is HTTPS (or loopback HTTP). Environment expressions are not supported. "
            "Administrators can select an operator destination without an extension manifest. "
            "After job success, an operator command rechecks approval and sends the signed "
            "deployment.requested request. A destination can also require a 60-second deployment "
            "proof signed by the installation for that job and request. "
            "Later jobs wait for delivery to stop or for the "
            "receiver to accept or reject the request. An uncertain outcome holds the environment "
            "until a signed query of the receiver's ledger settles it; a 404 from the ledger sends "
            "the same request again after the same checks, up to 4 attempts. After the last "
            "attempt an administrator records the outcome through the API. Members see the "
            "request's attempts and outcome on the deployment."
        ),
        "evidence": (
            "backend/hosting/tests/test_actions_m7_environments.py, backend/hosting/tests/test_actions_m7_deployments.py, "
            "backend/hosting/tests/test_actions_m7_deployment_requests.py, "
            "backend/hosting/tests/test_actions_m7_deployment_reconciliation.py, "
            "backend/hosting/tests/test_actions_m7_deployment_receiver.py"
        ),
        "target_milestone": "M7",
    },
    {
        "id": "security.secrets_environments_oidc",
        "area": "secrets_and_deployments",
        "status": "limited",
        "conditions": (
            "Administrators store repository and environment secrets (AES-256-GCM under an operator key "
            "file, 100 per scope, 48 KB each, never returned by the API) and rotate their keys. Jobs read "
            "them as secrets.NAME in step run, working-directory, env, with and continue-on-error, "
            "and in job env and outputs, not in if: conditions. A job receives only the names it reads, "
            "environment values override repository values, and runs from forks receive none. Values are "
            "masked in logs, and an output that contains one is dropped. Reading the whole secrets object "
            "or a computed name is refused at dispatch. A called workflow reads only the secrets its "
            "caller passes. The OIDC issuer serves discovery and RS256 signing keys from an operator key "
            "file, and a job granted id-token: write requests 5-minute identity tokens for its default or "
            "an operator-allowed audience; runs from forks cannot. Protected environments "
            "are listed as deployments.protected_environments."
        ),
        "evidence": (
            "backend/hosting/tests/test_actions_m7_secrets.py, backend/hosting/tests/test_actions_m7_secret_delivery.py, "
            "backend/hosting/tests/test_actions_m7_secret_executor.py, "
            "backend/hosting/tests/test_actions_m7_secret_evidence.py, backend/hosting/tests/test_actions_m7_oidc.py, "
            "backend/hosting/tests/test_actions_m7_oidc_tokens.py, backend/hosting/tests/test_actions_m7_oidc_verifier.py"
        ),
        "target_milestone": "M7",
    },
    {
        "id": "checks.required_and_forks",
        "area": "checks",
        "status": "limited",
        "conditions": (
            "A protected branch rule can require up to 16 jobs by workflow path and job ID. Every "
            "matrix cell must succeed in the latest attempt of the newest pull_request run for the "
            "pull request's current generation, base and head, under the path's current policy; "
            "anything else, including a tolerated failure, blocks with checks_required. Manual "
            "reports never satisfy it. A queue-only rule can also require the jobs to pass in a "
            "merge_group run on the exact candidate commit the queue then publishes. A member can "
            "approve a fork pull request's revision to run once as an untrusted run on isolated "
            "pools, with a contents: read token, no variables, environments or promotion, caches "
            "limited to its merge ref, and artifacts no other run reads. Queue checks for fork pull requests, Hybrid "
            "repositories and multi-pull-request batches are not supported yet."
        ),
        "evidence": (
            "backend/hosting/tests/test_actions_m8_requirements.py, "
            "backend/hosting/tests/test_actions_m8_queue.py, backend/hosting/tests/test_actions_m8_forks.py, "
            "backend/hosting/tests/test_actions_m8_fork_merge.py"
        ),
        "target_milestone": "M8",
    },
    {
        "id": "runners.windows_and_macos",
        "area": "platforms",
        "status": "unsupported",
        "conditions": "No native Windows or macOS pools are enrolled.",
        "evidence": None,
        "target_milestone": "M9",
    },
)


def document():
    """Return the versioned public capability manifest (no installation or caller data)."""
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "manifest_version": MANIFEST_VERSION,
        "engine_revision": ENGINE_REVISION,
        "execution_enabled": bool(getattr(settings, "ACTIONS_ENABLED", False)),
        "redistribution_enabled": False,
        "license_baseline": "MIT",
        "worker_runtime": {
            "language": "rust",
            "name": "gp-worker",
            "license": "MIT",
            "status": "m0_verified_disabled_in_m1",
        },
        "parser_packages": dict(PARSER_PACKAGES),
        "reviewed_action_pins": list(REVIEWED_ACTION_PINS),
        "capabilities": list(CAPABILITIES),
    }
