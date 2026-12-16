# GitHub Actions compatibility

Git Platform validates and records `.github/workflows/*.yml` and `.yaml` definitions and owner approval policies under `/api/v1/repos/{id}/actions`. M2 adds manual secret-free Linux shell dispatch via an enrolled supervisor, M3 adds durable pre/post-receive Git event capture, SQL-native lifecycle events, ordered glob/path filters, and 5-field IANA cron schedules, and M4 adds reviewed local/mirrored JS (`node20`/`node24`) and composite action execution, scoped smart-HTTP Git checkout, short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST/GraphQL compatibility APIs, and M5 adds multi-job graphs with `needs`, job outputs, matrices and concurrency groups — keeping execution **disabled by default** (`GIT_PLATFORM_ACTIONS_ENABLED=0`, independent of `GIT_PLATFORM_RUNNER`). Native workflows under `/api/v1/repos/{id}/automation` remain separate and unchanged.

## Capability manifest

The host serves the same versioned capability manifest at `GET /api/v1/actions/manifest` (`schema: git-platform/actions-compatibility`, `manifest_version: m6-3`). Every runtime capability starts `unsupported` until its milestone supplies passing verification.

| Capability | Status | Scope and limits | Target |
| --- | --- | --- | --- |
| `validation.static_profile` | `limited` | Bounded YAML, expression, and local dependency validation. Reports exact file, line, column, path, key, reason, and missing capability, including skipped jobs. Every report has `executable: false`. | M1 |
| `policy.owner_approval` | `limited` | Unrestricted repository owners validate, preview, approve, list, inspect history, and disable workflow policies bound by content fingerprint. | M1 |
| `execution.linux_shell` | `limited` | Secret-free Linux shell jobs when `GIT_PLATFORM_ACTIONS_ENABLED=1` and an eligible `ActionPool` + supervisor are enrolled. Uses cgroup v2 limits, kernel network denial, single-use permits, verified teardown, and delayed 30-day log publication. | M2 |
| `events.git_and_lifecycle` | `limited` | Durable pre/post-receive ref capture, SQL-native PR/issue/review/release/discussion/mirror/Hybrid-public events, ordered glob/diff filters, and 5-field IANA cron schedules (≥5 min). `pull_request_target` is held until M8; private space events are excluded. | M3 |
| `actions.js_and_composite_runtime` | `limited` | Reviewed local and mirrored JS (`node20`/`node24`) and composite actions (`pre`/`main`/`post`), post-checkout local tree digest verification, scoped smart-HTTP Git (`/_actions/git/`), short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST (`/_actions/api/v3/`) & GraphQL (`/_actions/graphql`). Hardcoded GitHub endpoints are blocked by default. | M4 |
| `graph.jobs_and_matrix` | `limited` | Multi-job graphs with `needs`, job-level `if`, job `outputs`, `continue-on-error`, and static or dynamic (`fromJSON`) matrices with `include`/`exclude`, `fail-fast`, and `max-parallel`. Limits: 256 jobs per workflow, 256 cells per matrix (checked before expansion), 512 jobs per run attempt, 960 KiB of JSON-encoded outputs per job, 1 MiB of `needs` context per job. Reruns of the whole graph, selected jobs or failed jobs, with the other finished jobs reused. | M5 |
| `graph.concurrency` | `limited` | Workflow- and job-level `concurrency` groups per repository, compared case-insensitively, with `cancel-in-progress` and `queue: single` or `queue: max`. Limits: 400 characters per group, 100 pending entries per `max` queue, 6 hours pending. Groups on reusable workflow call jobs are not yet supported. | M5 |
| `graph.reusable_workflows` | `limited` | Local reusable workflows (`./.github/workflows/…` at the run's commit) with typed `with:` inputs and `workflow_call` outputs, nested up to 10 levels. Called jobs run in the caller's run and count toward its 256-job limit together with the calls. A called job's token permissions are capped by the calling job's instead of being refused. A call's evaluated outputs are capped at 1 MiB. Remote reusable workflows, `secrets:`, matrices on call jobs and workflow-level `concurrency` in a called workflow are not yet supported. | M5 |
| `execution.containers_and_services` | `unsupported` | Container actions, service containers, and privileged operations are deferred to M2/M5. | M5 |
| `transfers.artifacts_and_cache` | `unsupported` | Artifact v4/v5 and cache v2 passed against the M0 local double. The server implements the artifact v4 and cache v2 services and their signed transfers and passes protocol tests; the original actions have not yet run against them in a guest. | M6 |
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
- `GET /api/v1/repos/{id}/actions/runs`, `/runs/{run_id}`, and `/runs/{run_id}/logs` expose run/job/step status and published non-expired logs (30-day retention). `/logs?job={job_id}` reads one job of the latest attempt, using an `id` from the run detail's `jobs`; without `job` it reads the first job. Logs remain hidden until cleanup verification and final checks complete.
- `POST /api/v1/repos/{id}/actions/runs/{run_id}/cancel` and `/rerun` cancel before permit or during execution, or append a rerun attempt with a fresh workspace. Cancelling a graph cancels unfinished jobs; jobs whose `if:` calls `always()` or `cancelled()` still run, and other dependents are skipped. The rerun body is `{"request_id": …}` for the whole graph, adds `"jobs": [<job keys>]` to rerun selected jobs, or `"failed": true` to rerun the failed and cancelled ones; see [Reruns](#reruns).
- `GET /api/v1/repos/{id}/actions/events` and `POST /api/v1/repos/{id}/actions/dispatches` expose durable captured events/diagnostics and typed `repository_dispatch` submissions. `process_actions_events` evaluates due schedules, processes pending events round-robin, and expires stale source pins within 32 operations / 30 seconds.
- `POST /api/v1/actions/supervisor/{poll,claims/{claim_id}/permit,claims/{claim_id}/heartbeat,claims/{claim_id}/observe}` provide the dedicated bearer-authenticated channel for the isolated Linux supervisor (`workers/actions/`). Operator CLIs (`enroll_actions_pool`, `dispatch_actions`, `reconcile_actions`, `process_actions_events`) bound work to 32 operations and 30 seconds per invocation.

### Source commits and approval fingerprints

The approval fingerprint hashes the workflow path, every validated file's exact bytes, every reviewed remote pin, the triggers, the runner pools, and the permission ceiling. It does not include the Git commit OID. A later commit that touches unrelated source files matches the active approval. Any change to the workflow file, a local composite action, a local reusable workflow, or a remote action pin changes the fingerprint and requires a new owner approval.

### Authority and failed admissions

Failed admissions (parse errors, unsupported keys, unapproved policies, or mismatched fingerprints) are persisted as `rejected` `ActionAttempt` rows with their diagnostics before any scheduling occurs. Changing repository grants, visibility, or disabling an active policy invalidates pending `ActionAttempt` rows immediately. Manual admissions bind the requesting token or session credential; revoking that credential invalidates the pending attempt on recheck.

### Job graph

Each run attempt stores the workflow's job templates with their expressions unevaluated. A job is created when every job in its `needs` has finished. The control plane then evaluates its `if:` and its `strategy` with the pinned `@actions/expressions` evaluator, using the `needs` results and outputs of the finished jobs. The supervisor evaluates step conditions, `${{ }}` templates, and job `outputs` with a Python port that is checked against the same evaluator on a shared expression corpus.

- A job without a status function in its `if:` runs only when every job it depends on, directly or indirectly, succeeded. A skipped job reports `needs_not_successful`; a false condition reports `condition_false`.
- A failed job with `continue-on-error` counts as `success` in `needs.<job>.result` and does not fail the run.
- Matrix cells are expanded in key order, then `exclude` removes cells, then `include` extends matching cells or adds new ones. Each cell is its own job, named `job (value, …)`, with its own `matrix` and `strategy` context. A matrix expression error, an empty matrix, or more than 256 cells fails that job with the reason in its status.
- With `fail-fast` (the default), a failed cell cancels its unfinished siblings. `max-parallel` limits how many cells of one job hold a claim at the same time.
- Job outputs that are undeclared, not strings, past the budget, or that contain a masked value are dropped. The supervisor keeps at most 960 KiB of outputs per job, measured as JSON-encoded, so the completion request fits the 1 MiB body limit. Matrix cell outputs merge in finish order, and an empty value never overwrites a set one.
- A job whose `needs` context (the results and outputs of the jobs it needs) exceeds 1 MiB fails with `needs_outputs_too_large` instead of being evaluated.
- A step's `continue-on-error` may be an expression; the supervisor evaluates it when the step fails and reports the verdict, which the control plane records.
- The attempt finishes when every template has jobs and every job has finished. A cancelled run ends `cancelled`. Otherwise the attempt is `failed` when a job failed without `continue-on-error`, `cancelled` when a job was cancelled, and `succeeded` when neither happened. A `workflow_run` `completed` event is captured once, when the attempt finishes.

### Reusable workflows

A job can call another workflow in the same repository with `uses: ./.github/workflows/<file>.yml`, if that workflow has a `workflow_call` trigger (`on: workflow_call`, in a list, or as a mapping with inputs and outputs). The called workflow is read from the run's commit and approved together with the caller. At dispatch, its jobs are copied into the caller's job graph: a job `test` in the workflow that job `build` calls becomes the job `build/test`, shown as `build / test`, in the caller's run.

- The call is decided when every job in its `needs` has finished. Its `if:` is evaluated like a job's. Then its `with:` values are evaluated and checked against the called workflow's typed inputs: a `boolean` input needs a boolean, a `number` input a number, and a `string` input a scalar. An input that is not given takes its `default`, or `false`, `0` or `""` when it has none. An undeclared input fails the call with `call_input_unknown`, a missing required input with `call_input_missing`, and a value of the wrong type with `call_input_type`.
- The jobs inside a call start only after the call's decision, and read the call's inputs as `inputs`. Their `needs` names refer to jobs in the same called workflow.
- A call whose `if:` is false, or whose needs did not succeed, ends every job inside it `skipped`. A call whose inputs fail ends every job inside it `failed` with the input error as the reason.
- `needs.<call>.result` combines all jobs inside the call. `needs.<call>.outputs` are the called workflow's `workflow_call` outputs, evaluated from its jobs' outputs when a dependent needs them. An output that cannot be evaluated is empty. Only the outputs of jobs that the output expressions name are read, so other job outputs inside the call do not count toward the dependent's 1 MiB `needs` limit. When a call's evaluated outputs exceed 1 MiB, every job that needs the call fails with `needs_outputs_too_large`. A reusable-call job whose own `needs` context exceeds 1 MiB fails the same way, together with every job inside it.
- A called job's token permissions are the intersection of its own (or its workflow's) permissions, the repository ceiling and the calling job's effective permissions. GitHub refuses a called job that asks for more than its caller has; here the extra permissions are removed instead.
- Calls nest up to 10 levels. Validation refuses call cycles. A run can hold at most 256 jobs and calls in total, counting each called workflow once per call. A full rerun decides every call again; a partial rerun keeps the decision of a call that ran when only jobs inside it rerun.
- Remote reusable workflows, `secrets:` and a `strategy` matrix on a call job are not supported yet. `concurrency` on a call job, and workflow-level `concurrency` in a called workflow, are refused by validation.

### Reruns

A rerun appends a new attempt to the run once the latest attempt has finished. It uses the latest approved policy, which must still match the run's pinned workflow revision and trigger.

- A full rerun starts the whole graph again from its root jobs.
- `"jobs"` lists 1 to 256 job keys from the run detail (`build`, or `build/test` for a job inside a call). A selected call reruns every job inside it. `"failed": true` selects every job that failed or was cancelled, including a failure tolerated by `continue-on-error`, and is refused with `actions_rerun_nothing_failed` when there is none. An unknown key is refused with `actions_rerun_unknown_job`.
- The selection grows to every job that needs a selected job, directly or through a call that contains one. A job inside a call that did not run takes the whole call with it, since its jobs need the call's decision.
- Every other job is reused: its finished row from the previous attempt is copied with its status, conclusion and outputs, and `reused_from` names the row that ran. Its steps and logs are read from that row. A partial rerun needs a graph whose kept jobs all finished; otherwise it is refused with `actions_rerun_requires_full`.
- `github.actor` stays the user whose event started the run, and `github.triggering_actor` is the user who asked for the rerun. The rerun runs with the requester's credential, and both users must be able to push: the rerun is refused with `actions_rerun_actor_unauthorized` when the original actor is inactive or lost push access, and a waiting rerun is invalidated with `grant_changed` for the same reason.

### Concurrency groups

A workflow-level `concurrency` group is evaluated once, before any job of the run is created, with the run's contexts. A job-level group is evaluated per matrix cell when the cell is created, so it can also use `needs`, `matrix` and `strategy`. Groups belong to the repository and compare case-insensitively, as upstream.

- One run or job holds a group at a time. With `queue: single` (the default) at most one entry waits: a newer entry replaces the waiting one, which ends `cancelled` with `concurrency_replaced`. With `queue: max`, up to 100 entries wait and start in arrival order; one more is refused with `concurrency_queue_full`.
- With `cancel-in-progress: true`, the new entry cancels the holder (`concurrency_cancelled`) and waits. The holder keeps the group until its cleanup is proven and it has finished, so two holders of a group never overlap. Validation rejects `cancel-in-progress: true` combined with `queue: max`.
- A run waiting for its workflow group reports `waiting` with reason `concurrency_pending` and has no jobs yet; its run timeout starts when it acquires the group. A job waiting for its group cannot be claimed, and its 30-minute capacity timeout starts when it acquires the group, but the wait counts toward the run timeout. An entry still waiting after 6 hours is cancelled with `concurrency_wait_timeout`.
- A job whose group is the workflow group its own run holds would wait forever, so it is cancelled with `concurrency_deadlock`. A group expression that is empty, longer than 400 characters, or fails to evaluate fails the run or job with `concurrency_invalid`.
- The reconciler releases groups whose holder finished without releasing them, and promotes the next waiting entry.

### Artifact storage

Actions artifacts use the same private store as [native workflow artifacts](runs.md#private-workflow-artifacts). The server implements the artifact v4 service that `upload-artifact` v4 and `download-artifact` v5 call. Protocol tests replay their recorded requests; the original actions have not yet run against it in a guest.

- Each job receives `ACTIONS_RUNTIME_TOKEN`, valid while the job holds its claim. The actions read the run and job IDs from it, and every request must name the job's own IDs.
- Creating an artifact reserves 8 MiB, the per-file limit, because the request does not state a size. The reservation and one file count against the repository quota, together with stored native and Actions artifacts. One run attempt may hold at most 16 MiB, so at most two uploads can be open at once.
- Bytes go to a signed upload URL as one blob or as blocks. A block list must name the received blocks in order. Finalizing checks the length and SHA-256 digest against the staged bytes. For an archive, it also reads the zip directory without unpacking and refuses unsafe names, links, overlapping entries, more than 4,096 entries or more than 256 MiB of declared content. The verified file becomes read-only before its row is committed.
- An artifact name is unique among a run attempt's open uploads and stored artifacts. `overwrite: true` deletes the job's own artifact first; a job cannot delete another job's artifact. A refused archive keeps the upload open so it can be abandoned.
- A job can list and download its own artifacts and those of the jobs it needs, directly or through other needed jobs, including jobs a rerun reused. Matrix cells of the same job do not read each other's artifacts. A newer attempt's artifact hides an older one with the same name. Download URLs expire after 10 minutes and accept one byte range. Access across runs is not available yet.
- The reconciler closes uploads that expired (after six hours) or whose job stopped running, and deletes files that no upload or artifact owns. Actions artifacts expire with native ones.

### Dependency caches

`actions/cache` v4 and later save and restore through the cache service v2 that the server implements. The executor sets `ACTIONS_CACHE_SERVICE_V2`. Protocol tests replay the pinned client's requests; the original actions have not yet run against the service in a guest. The client uses service v2 only when `GITHUB_SERVER_URL` names `github.com`, a `*.ghe.com` host or a `*.localhost` host. With any other origin it falls back to service v1, which the server refuses.

- An entry belongs to one repository and one scope: the run's branch or tag, or `refs/pull/<n>/merge` for a pull request. A lookup searches the job's own scope, then the pull request's base branch, then the default branch. Within a scope it tries the exact key, then the key as a prefix, then each restore key as a prefix, and takes the newest entry of the same version. Keys are case-sensitive.
- Runs for `push`, `schedule`, `workflow_dispatch`, `repository_dispatch`, `create`, `release` and `pull_request` save to their own scope. Other events, such as comments, reviews and `workflow_run`, act on untrusted input: they restore but do not save. A dispatched run has no recorded branch yet, so it restores from the default branch and does not save.
- The first job to save a key and version in a scope wins. A later save of the same key and version is skipped with a warning in the job log.
- An entry holds at most 64 MiB, the server's request limit, because the client uploads archives of up to 128 MiB in a single request. Each repository has a 1 GiB budget (`GIT_PLATFORM_ACTIONS_CACHE_BYTES`) and at most 512 entries, and `GIT_PLATFORM_ACTIONS_CACHE_TOTAL_BYTES` (default 8 GiB) caps all repositories together. An upload in progress counts at the full entry limit. To make room, a save evicts the least recently used entries, skipping any restored in the last 10 minutes; if that is not enough, the save is skipped with a warning.
- A download checks the archive's SHA-256 digest before sending it. A damaged or missing archive is removed; the restore fails with a warning and the job continues without the cache. A download already in progress completes even if its entry is evicted.
- Entries not restored for 7 days expire. The reconciler closes uploads whose job stopped or that are older than six hours, and deletes files that no entry owns.
- A request to cache service v1 (`_apis/artifactcache`) is refused with `actions_cache_legacy_protocol` and fails the job.
