# GitHub Actions compatibility

Git Platform validates and records `.github/workflows/*.yml` and `.yaml` definitions and owner approval policies under `/api/v1/repos/{id}/actions`. M2 adds manual single-job secret-free Linux shell dispatch via an enrolled supervisor, M3 adds durable pre/post-receive Git event capture, SQL-native lifecycle events, ordered glob/path filters, and 5-field IANA cron schedules, and M4 adds reviewed local/mirrored JS (`node20`/`node24`) and composite action execution, scoped smart-HTTP Git checkout, short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST/GraphQL compatibility APIs — keeping execution **disabled by default** (`GIT_PLATFORM_ACTIONS_ENABLED=0`, independent of `GIT_PLATFORM_RUNNER`). Native workflows under `/api/v1/repos/{id}/automation` remain separate and unchanged.

## Capability manifest

The host serves the same versioned capability manifest at `GET /api/v1/actions/manifest` (`schema: git-platform/actions-compatibility`, `manifest_version: m4-1`). Every runtime capability starts `unsupported` until its milestone supplies passing verification.

| Capability | Status | Scope and limits | Target |
| --- | --- | --- | --- |
| `validation.static_profile` | `limited` | Bounded YAML, expression, and local dependency validation. Reports exact file, line, column, path, key, reason, and missing capability, including skipped jobs. Every report has `executable: false`. | M1 |
| `policy.owner_approval` | `limited` | Unrestricted repository owners validate, preview, approve, list, inspect history, and disable workflow policies bound by content fingerprint. | M1 |
| `execution.linux_shell` | `limited` | Single-job secret-free Linux shell manual dispatch (`workflow_dispatch`) when `GIT_PLATFORM_ACTIONS_ENABLED=1` and an eligible `ActionPool` + supervisor are enrolled. Uses cgroup v2 limits, kernel network denial, single-use permits, verified teardown, and delayed 30-day log publication. | M2 |
| `events.git_and_lifecycle` | `limited` | Durable pre/post-receive ref capture, SQL-native PR/issue/review/release/discussion/mirror/Hybrid-public events, ordered glob/diff filters, and 5-field IANA cron schedules (≥5 min). `pull_request_target` is held until M8; private space events are excluded. | M3 |
| `actions.js_and_composite_runtime` | `limited` | Reviewed local and mirrored JS (`node20`/`node24`) and composite actions (`pre`/`main`/`post`), post-checkout local tree digest verification, scoped smart-HTTP Git (`/_actions/git/`), short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST (`/_actions/api/v3/`) & GraphQL (`/_actions/graphql`). Hardcoded GitHub endpoints are blocked by default. | M4 |
| `execution.containers_and_services` | `unsupported` | Container actions, service containers, and privileged operations are deferred to M2/M5. | M5 |
| `transfers.artifacts_and_cache` | `unsupported` | Artifact v4/v5 and cache v2 passed against the M0 local double. Production storage starts in M6. | M6 |
| `security.secrets_environments_oidc` | `unsupported` | Encrypted secrets, protected environments, and OIDC start in M7. | M7 |
| `checks.required_and_forks` | `unsupported` | Required Actions checks, fork isolation, and merge queue support start in M8. | M8 |
| `runners.windows_and_macos` | `unsupported` | No native Windows or macOS pools are enrolled. | M9 |

Redistribution of third-party actions, Node runtimes, and guest images remains disabled. The four pinned actions (`actions/checkout` v4.4.0, `actions/upload-artifact` v4.6.2, `actions/download-artifact` v5.0.0, `actions/cache` v4.3.0) are MIT-licensed and recognized only for static validation and M0 trials.

## Policy and approval contract

Only an unrestricted, active repository owner can validate, approve, or disable an Actions policy. Scoped repository tokens, collaborators, and visitors are refused.

- `POST /api/v1/repos/{id}/actions/validate` takes `path` and `ref` (branch name, full ref, or 40-character commit OID). It reads the commit snapshot outside SQL under the repository lock and returns the validation status, diagnostics, triggers, runner pools, limits, approval fingerprint, and changed pins compared with the current policy. It writes nothing.
- `POST /api/v1/repos/{id}/actions/approve` takes `path`, `ref`, `version` (expected current version, `0` for the first approval), and a UUID `request_id`. It refuses invalid or unsupported workflows and appends an immutable `ActionPolicy` version when the version matches. Repeating the same `request_id` with identical inputs returns the saved response; reusing it with different inputs returns `409 request_id_conflict`.
- `GET /api/v1/repos/{id}/actions` lists the latest policy per workflow path for repository members.
- `GET /api/v1/repos/{id}/actions/{policy_id}` returns one policy version and its recorded dependency pins. `GET /api/v1/repos/{id}/actions/{policy_id}/history` returns paginated policy history for that workflow path.
- `POST /api/v1/repos/{id}/actions/{policy_id}/disable` takes `request_id`, appends a disabled policy version (`version + 1`), and invalidates pending/waiting admissions bound to that workflow path.
- `POST /api/v1/repos/{id}/actions/{policy_id}/dispatch` takes `ref`, `inputs` (object of typed `workflow_dispatch` inputs), and `request_id`. Requires push permission, `GIT_PLATFORM_ACTIONS_ENABLED=1`, an active approved policy matching the commit fingerprint, and an enrolled eligible Linux pool.
- `GET /api/v1/repos/{id}/actions/runs`, `/runs/{run_id}`, and `/runs/{run_id}/logs` expose run/job/step status and published non-expired logs (30-day retention). Logs remain hidden until cleanup verification and final checks complete.
- `POST /api/v1/repos/{id}/actions/runs/{run_id}/cancel` and `/rerun` cancel before permit or during execution, or append a full rerun attempt with a fresh workspace.
- `GET /api/v1/repos/{id}/actions/events` and `POST /api/v1/repos/{id}/actions/dispatches` expose durable captured events/diagnostics and typed `repository_dispatch` submissions. `process_actions_events` evaluates due schedules, processes pending events round-robin, and expires stale source pins within 32 operations / 30 seconds.
- `POST /api/v1/actions/supervisor/{poll,claims/{claim_id}/permit,claims/{claim_id}/heartbeat,claims/{claim_id}/observe}` provide the dedicated bearer-authenticated channel for the isolated Linux supervisor (`workers/actions/`). Operator CLIs (`enroll_actions_pool`, `dispatch_actions`, `reconcile_actions`, `process_actions_events`) bound work to 32 operations and 30 seconds per invocation.

### Source commits and approval fingerprints

The approval fingerprint hashes the workflow path, every validated file's exact bytes, every reviewed remote pin, the triggers, the runner pools, and the permission ceiling. It does not include the Git commit OID. A later commit that touches unrelated source files matches the active approval. Any change to the workflow file, a local composite action, a local reusable workflow, or a remote action pin changes the fingerprint and requires a new owner approval.

### Authority and failed admissions

Failed admissions (parse errors, unsupported keys, unapproved policies, or mismatched fingerprints) are persisted as `rejected` `ActionAttempt` rows with their diagnostics before any scheduling occurs. Changing repository grants, visibility, or disabling an active policy invalidates pending `ActionAttempt` rows immediately. Manual admissions bind the requesting token or session credential; revoking that credential invalidates the pending attempt on recheck.
