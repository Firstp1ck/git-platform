# GitHub Actions compatibility

Git Platform validates and records `.github/workflows/*.yml` and `.yaml` definitions and owner approval policies under `/api/v1/repos/{id}/actions`. M2 adds manual secret-free Linux shell dispatch via an enrolled supervisor, M3 adds durable pre/post-receive Git event capture, SQL-native lifecycle events, ordered glob/path filters, and 5-field IANA cron schedules, and M4 adds reviewed local/mirrored JS (`node20`/`node24`) and composite action execution, scoped smart-HTTP Git checkout, short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST/GraphQL compatibility APIs, and M5 adds multi-job graphs with `needs`, job outputs, matrices and concurrency groups — keeping execution **disabled by default** (`GIT_PLATFORM_ACTIONS_ENABLED=0`, independent of `GIT_PLATFORM_RUNNER`). Native workflows under `/api/v1/repos/{id}/automation` remain separate and unchanged.

## Capability manifest

Run `gp --anonymous actions manifest` or read `GET /api/v1/actions/manifest` for the installation's current manifest. The `git-platform/actions-compatibility` schema reports the manifest version, engine revision and execution switch separately. Use `gp --anonymous --json actions manifest` for the full conditions and evidence. Every runtime capability starts `unsupported` until its milestone supplies passing verification.

| Capability | Status | Scope and limits | Target |
| --- | --- | --- | --- |
| `validation.static_profile` | `limited` | Bounded YAML, expression, and local dependency validation. Reports exact file, line, column, path, key, reason, and missing capability, including skipped jobs. Every report has `executable: false`. | M1 |
| `policy.owner_approval` | `limited` | Unrestricted repository owners validate, preview, approve, list, inspect history, and disable workflow policies bound by content fingerprint. | M1 |
| `execution.linux_shell` | `limited` | Linux shell jobs when `GIT_PLATFORM_ACTIONS_ENABLED=1` and an eligible `ActionPool` + supervisor are enrolled. Uses cgroup v2 limits, kernel network denial, single-use permits, verified teardown, and delayed 30-day log publication. | M2 |
| `events.git_and_lifecycle` | `limited` | Durable pre/post-receive ref capture, SQL-native PR/issue/review/release/discussion/mirror/Hybrid-public events, ordered glob/diff filters, 5-field IANA cron schedules (≥5 min), and `merge_group` for queue checks. `pull_request_target` is held; private space events are excluded. | M3 |
| `actions.js_and_composite_runtime` | `limited` | Reviewed local and mirrored JS (`node20`/`node24`) and composite actions (`pre`/`main`/`post`), post-checkout local tree digest verification, scoped smart-HTTP Git (`/_actions/git/`), short-lived `GITHUB_TOKEN`/transfer grants, and bounded local REST (`/_actions/api/v3/`) & GraphQL (`/_actions/graphql`). Hardcoded GitHub endpoints are blocked by default. | M4 |
| `graph.jobs_and_matrix` | `limited` | Multi-job graphs with `needs`, job-level `if`, job `outputs`, `continue-on-error`, and static or dynamic (`fromJSON`) matrices with `include`/`exclude`, `fail-fast`, and `max-parallel`. Limits: 256 jobs per workflow, 256 cells per matrix (checked before expansion), 512 jobs per run attempt, 960 KiB of JSON-encoded outputs per job, 1 MiB of `needs` context per job. Reruns of the whole graph, selected jobs or failed jobs, with the other finished jobs reused. | M5 |
| `graph.concurrency` | `limited` | Workflow- and job-level `concurrency` groups per repository, compared case-insensitively, with `cancel-in-progress` and `queue: single` or `queue: max`. Limits: 400 characters per group, 100 pending entries per `max` queue, 6 hours pending. Groups on reusable workflow call jobs are not yet supported. | M5 |
| `graph.reusable_workflows` | `limited` | Local reusable workflows (`./.github/workflows/…` at the run's commit) with typed `with:` inputs and `workflow_call` outputs, nested up to 10 levels. Called jobs run in the caller's run and count toward its 256-job limit together with the calls. A called job's token permissions are capped by the calling job's instead of being refused. A call's evaluated outputs are capped at 1 MiB. A call passes secrets with `secrets: inherit` or a mapping of exact `secrets.NAME` values (see [Reusable workflows](#reusable-workflows)). Remote reusable workflows, matrices on call jobs and workflow-level `concurrency` in a called workflow are not yet supported. | M5 |
| `execution.containers_and_services` | `unsupported` | Container actions, service containers, and privileged operations are deferred to M2/M5. | M5 |
| `transfers.artifacts_and_cache` | `unsupported` | Artifact v4/v5 and cache v2 passed against the M0 local double. The server implements the artifact v4 and cache v2 services, their signed transfers and cross-run artifact reads through the REST API, and passes protocol tests; the original actions have not yet run against them in a guest. | M6 |
| `contexts.repository_variables` | `limited` | Repository variables in the `vars` context, managed by administrators on the web, in `gp` and through the API, with GitHub's name rules and limits: 48 KiB per value, 500 per repository, 256 KiB per run. Each attempt reads the values current when it starts. Environment variables override them in jobs that name the environment (see `deployments.protected_environments`). Owner-level variables are not available. | M7 |
| `deployments.protected_environments` | `limited` | Jobs naming a literal environment wait for its rules: up to 6 reviewers (one approval, never from the person who started the run), a wait timer up to 43,200 minutes, and all, protected or selected branch policies. No administrator override; approvals expire after 30 days, and a change to the environment fails waiting jobs. Environments must exist first. Environment variables (100 and 256 KiB per environment) override repository variables in the job's `env` and steps. Environment secrets override repository secrets. Deployment records and `url` are described under [Environments](#environments). An environment can name an operator destination as its receiver, which gets one signed request per successful deployment and holds later deployments until it answers (see [Deployment receivers](#deployment-receivers)). An unanswered request is settled by a signed query of the receiver's ledger or, after 4 attempts, by an administrator. Environment expressions are not supported. | M7 |
| `security.secrets_environments_oidc` | `limited` | Administrators store and rotate encrypted repository and environment secrets, and jobs read the ones they name through the `secrets` context (see [Secrets](#secrets)), including through reusable workflow calls. A job granted `id-token: write` requests short-lived signed identity tokens from the installation's OIDC issuer (see [Job identity tokens](#job-identity-tokens)); runs from forks cannot. Protected environments are listed as `deployments.protected_environments`. | M7 |
| `checks.required_and_forks` | `limited` | Protected branch rules can require Actions jobs (see Required Actions jobs), and queue-only rules can require them to pass on the exact merge commit through `merge_group` (see Queue checks). A member can approve a fork pull request's revision to run once as an untrusted run on isolated pools (see Fork pull requests). Queue checks for fork pull requests, Hybrid repositories and multi-pull-request batches are not supported yet. | M8 |
| `runners.windows_and_macos` | `unsupported` | No native Windows or macOS pools are enrolled. | M9 |

Redistribution of third-party actions, Node runtimes, and guest images remains disabled. The four pinned actions (`actions/checkout` v4.4.0, `actions/upload-artifact` v4.6.2, `actions/download-artifact` v5.0.0, `actions/cache` v4.3.0) are MIT-licensed and recognized only for static validation and M0 trials.

## Policy and approval contract

Repository members can open **Actions** in the repository navigation or under **More** on smaller screens. The list shows the latest policy for each YAML workflow, including disabled policies. Choose a workflow path to inspect the recorded commit, approval fingerprint, permissions and dependencies. **Version history** opens earlier revisions. An earlier approval stays in the history even if the owner later disabled the workflow.

Approval records what the owner reviewed. A run still needs an eligible runner and execution enabled on the server. If the server lacks the Actions routes, you can still use **Runs** for native workflows.

Use [`gp actions workflow`](../cli/README.md#inspect-yaml-actions-workflows) to inspect policies, their history and the jobs a branch requires. A policy ID selects one revision. The [shared examples](fixtures/actions.json) show the response fields.

Only an unrestricted, active repository owner can validate, approve, or disable an Actions policy. Scoped repository tokens, collaborators, and visitors are refused.

To review a workflow on the web, open **Actions → Preview workflow**. Enter the path, such as `.github/workflows/ci.yml`, and a branch, full ref or commit. Select **Validate**. You can enter a new path even when the list of policies is empty.

Check the resolved commit and the changes to files and action pins. The report compares the approval fingerprint with the current policy. Before the first approval, the current version is 0. For an invalid or unsupported workflow, use the locations in **Diagnostics** to find what needs to change. Editing either field clears the report. You can validate again without creating a policy or starting a run.

For a valid report, select **Approve workflow**. Check the path, full commit and expected policy version, then select **Confirm approval**. The server uses that commit even if the branch has moved. If someone changed the policy, select **Validate again** and review the new comparison. **Already approved** links to the matching revision.

Approval records a policy without starting a run. The server resolves action pins again when you confirm. If the recorded fingerprint differs from the preview, the approval still took effect. Open the linked revision to check which pins the server recorded.

If the result is unknown, keep the page open and select **Retry approval**. The browser sends the same request ID so the server can return the original receipt without creating another revision. Leaving the page discards the retry. Check the policy list and version history before submitting again, since someone may have changed the policy after the server issued the receipt.

To disable a workflow, find its latest approved version in **Actions** and select **Disable workflow**. Check the path, version, policy ID and commit, then select **Confirm disable**. The server adds a disabled revision and invalidates pending and waiting attempts for that path. To stop a run that already started, use the Actions API to cancel it separately. To enable the workflow again, preview and approve a commit.

If you lose the reply, keep the page open and select **Retry disable**. The retry uses the original policy ID and request ID. For example, if disabling version 1 created version 2 and you approved version 3 in another session before retrying, the receipt still links to version 2. Version 3 stays enabled. Check the policy list for the current version.

The [CLI approval guide](../cli/README.md#review-and-approve-a-yaml-actions-workflow) shows how to preview a branch, approve the exact commit and recover a lost response. Check the report's `status` even when validation exits successfully. The server resolves pins again when you approve, so compare the recorded pins and fingerprint with the preview.

If you have push access, open **Actions** and select **Run workflow** next to an approved workflow with a `workflow_dispatch` trigger. The page starts with the approved commit. To run on a different commit, enter its full 40-character lowercase ID. The workflow and its dependencies must still match the approval.

Use **Add input** for each value you want to supply. Copy the input names from the workflow file. Choose **Text** for strings and choices, **Number** for numbers or **Boolean** for true and false. Leaving out a row lets the server apply the workflow default. An empty text field sends an empty string. Repository members can see recorded inputs, so keep secrets in the secrets service.

Select **Review run**, check the policy, commit and inputs, then select **Start run**. If the reply is lost, keep the page open and select **Retry run request**. The page resends the same request ID, commit and inputs. Starting a fresh request could create another run.

The receipt shows the run ID and status at admission, before the server creates jobs. Select **View Actions run** for current progress. You can also [dispatch from gp](../cli/README.md#dispatch-an-approved-yaml-actions-workflow).

### Inspect a workflow run

Repository members can open **Actions runs** from **Actions** or **Runs**. Choose a run number to see its commit, policy revision and attempt history. Use **Refresh run** to check for changes. For the CLI or API, use the ID beside the run number with [gp actions run show](../cli/README.md#inspect-yaml-actions-runs) or `GET /api/v1/repos/{id}/actions/runs/{run_id}`.

The latest attempt shows jobs and matrix cells. Expand **Steps** to see the recorded results and durations. The page shows counts for inputs and step outputs and hides their values. **Reused** identifies a job kept from an earlier attempt. Its steps and logs belong to the original job.

Open **Dependency graph** to see what a job is waiting for. Select a job or reusable workflow call. **Prerequisites** lists what must finish first, and **Dependents** lists what waits for that selection. Follow either direction by choosing a name. **Call members** shows the jobs and calls inside a reusable workflow. Use **Inside call** to go back up a level.

Choose **List** for a keyboard-accessible index of all jobs and calls, including those with no dependencies. Use **Previous** and **Next** to read longer groups six at a time. Matrix cells appear under **Job rows** with their own IDs and statuses. A declared job can appear before the scheduler creates any rows for it. If a rerun starts while the [graph](#job-graph) loads, select **Refresh run** to see the new attempt.

Open **Artifacts** to see the [outputs](#artifact-storage) from all attempts. Check the artifact ID, job and attempt before choosing **Verify download**. A reused job keeps its original artifact. A later attempt may use the same name for another file.

The browser checks the byte count and SHA-256, then requests the list again to confirm access and the selected file’s details. Choose **Download artifact-ID** to save the verified bytes. **Dismiss** discards the temporary copy. Closing the panel, refreshing it or reaching expiry also clears that copy. **Not promotable** can mean that the filename is unsuitable for a release. If the download is available, you can still verify and save it.

Under **Steps**, look for notices, warnings and errors from workflow commands and problem matchers. These annotations appear once the job publishes its results and only while its log is available. They have a separate count from ordinary outputs. File paths appear as plain text, and masked text stays masked.

Use **Next** above the annotations to read the next five. A long message has its own **Next** button. If the page cannot read a step’s annotations, it flags that step and keeps the other results visible.

For a job waiting on an environment, check the review status, wait timer and expiry. If the review list is unavailable or belongs to a different attempt, refresh the run. A missing review alone does not establish approval.

On the latest **Actions run**, find **Review** for the environment. A listed reviewer can decide even with read-only access. The person who started the run cannot approve or reject it. Check the attempt and every listed job and matrix cell. **Approve** or **Reject** applies to the entire pending set for that environment. You can add a comment before confirming. Approval still respects any remaining wait timer. Rejection fails the affected jobs and can cancel other matrix cells.

If the reply is lost, stay on the page and use **Retry original review**. The receipt lists the result for each gate. A gate can expire before the decision, or a job can already have ended. A receipt from an earlier attempt does not decide a newer one. Refresh and review any new gates separately.

### Cancel or rerun a workflow

Repository writers can open a run and choose **Cancel run** or, once the attempt has finished, **Rerun scope**. Check the workflow, commit and observed attempt before confirming. The server applies a new request to the latest attempt when it handles the request. Another writer can start a new attempt while you have the page open.

**Confirm cancellation** asks running jobs to stop. Cleanup can continue and jobs with conditions such as `always()` or `cancelled()` can still start. Use **Refresh run** to check their progress.

For a rerun, choose **Whole run**, **Failed and cancelled jobs** or **Selected jobs or calls**. Enter comma-separated workflow keys such as `build, call/test` for a selection. Use the key before the numeric ID in the job details. A selected job includes all its matrix cells and dependent jobs. Selecting a call includes the jobs inside it. Choose **Review rerun** and then **Confirm rerun**. If the server requires a whole rerun, you must select and confirm that scope yourself.

If the reply is lost, stay on the page and choose **Retry original request**. This repeats the same request ID and selection. If the server already recorded the operation, it returns that receipt even if a newer attempt exists. Otherwise the retry can still start the operation. **Refresh run** keeps the retry available. Leaving the page or reloading the browser discards it.

You can also [cancel or rerun a workflow with gp](../cli/README.md#cancel-or-rerun-a-yaml-actions-run). To retry, use the original request ID and the same selection in the same order.

### Read and search a job log

After cleanup and final checks, open **View log** beside a job in the latest attempt. If a rerun has replaced the job ID in an old link, go **Back to run**, refresh the run and open the job again. A reused job has a new ID and shows the original output.

Enter 1–200 characters in **Find text** and press Enter. Search is case-sensitive and treats characters such as `*` literally. Shift+Enter adds a line break. Choose 0–10 **Context lines** on each side of a match. The default is two. Context stops at the edge of each log chunk. Search runs in your browser and checks the entire published log, including lines on other pages. **Refresh log** clears the search.

Each page shows up to 100 lines. On a long line, use **Previous part** and **Next part** to read the rest. If the server truncated the log, the page says so. Search can only find text the server kept.

From the [CLI](../cli/README.md#read-and-search-yaml-actions-logs), use `gp actions run logs ID RUN --job ROW_ID --find TEXT` with the job row ID from the latest attempt. Omitting `--job` selects the first job, which may have no published log.

### Workflow and run API

- `POST /api/v1/repos/{id}/actions/validate` takes `path` and `ref` (branch name, full ref, or 40-character commit OID). It reads the commit snapshot outside SQL under the repository lock and returns the validation status, diagnostics, triggers, runner pools, limits, approval fingerprint, and changed pins compared with the current policy. It writes nothing.
- `POST /api/v1/repos/{id}/actions/approve` takes `path`, `ref`, `version` (expected current version, `0` for the first approval), and a UUID `request_id`. It refuses invalid or unsupported workflows and appends an immutable `ActionPolicy` version when the version matches. Repeating the same `request_id` with identical inputs returns the saved response; reusing it with different inputs returns `409 request_id_conflict`.
- `GET /api/v1/repos/{id}/actions` lists the latest policy per workflow path for repository members.
- `GET /api/v1/repos/{id}/actions/{policy_id}` returns one policy version and its recorded dependency pins. `GET /api/v1/repos/{id}/actions/{policy_id}/history` returns paginated policy history for that workflow path.
- `POST /api/v1/repos/{id}/actions/{policy_id}/disable` takes `request_id`, appends a disabled policy version (`version + 1`), and invalidates pending/waiting admissions bound to that workflow path.
- `POST /api/v1/repos/{id}/actions/{policy_id}/dispatch` takes `ref`, `inputs` (object of typed `workflow_dispatch` inputs), and `request_id`. Requires push permission, `GIT_PLATFORM_ACTIONS_ENABLED=1`, an active approved policy matching the commit fingerprint, and an enrolled eligible Linux pool.
- `GET /api/v1/repos/{id}/actions/runs`, `/runs/{run_id}`, and `/runs/{run_id}/logs` expose run/job/step status and published non-expired logs (30-day retention). `/logs?job={job_id}` reads one job of the latest attempt, using an `id` from the run detail's `jobs`; without `job` it reads the first job. Logs remain hidden until cleanup verification and final checks complete.
- Repository members can read the latest attempt’s [job graph](#job-graph) with `GET /api/v1/repos/{id}/actions/runs/{run_id}/graph`. It takes no query parameters.
- `POST /api/v1/repos/{id}/actions/runs/{run_id}/cancel` and `/rerun` cancel before permit or during execution, or append a rerun attempt with a fresh workspace. Cancelling a graph cancels unfinished jobs; jobs whose `if:` calls `always()` or `cancelled()` still run, and other dependents are skipped. The rerun body is `{"request_id": …}` for the whole graph, adds `"jobs": [<job keys>]` to rerun selected jobs, or `"failed": true` to rerun the failed and cancelled ones; see [Reruns](#reruns).
- `GET /api/v1/repos/{id}/actions/events` and `POST /api/v1/repos/{id}/actions/dispatches` expose durable captured events/diagnostics and typed `repository_dispatch` submissions. `process_actions_events` evaluates due schedules, processes pending events round-robin, and expires stale source pins within 32 operations / 30 seconds.
- `POST /api/v1/actions/supervisor/{poll,claims/{claim_id}/permit,claims/{claim_id}/heartbeat,claims/{claim_id}/observe}` provide the dedicated bearer-authenticated channel for the isolated Linux supervisor (`workers/actions/`). Operator CLIs (`enroll_actions_pool`, `dispatch_actions`, `reconcile_actions`, `process_actions_events`) bound work to 32 operations and 30 seconds per invocation.

### Source commits and approval fingerprints

The approval fingerprint hashes the workflow path, every validated file's exact bytes, every reviewed remote pin, the triggers, the runner pools, and the permission ceiling. It does not include the Git commit OID. A later commit that touches unrelated source files matches the active approval. Any change to the workflow file, a local composite action, a local reusable workflow, or a remote action pin changes the fingerprint and requires a new owner approval.

### Call another action from a local composite

A local composite can call another local action or a reviewed bundle. Check out the consuming repository before invoking the composite. Local paths start at the workspace root, even inside another action.

For example, this `.github/actions/outer/action.yml` passes a value into a second action and returns its `result` output to the workflow as `answer`.

```yaml
name: Outer
description: Return the result of a local action
inputs:
  label:
    description: Label for the child
    required: true
outputs:
  answer:
    description: Result from the child
    value: ${{ steps.child.outputs.result }}
runs:
  using: composite
  steps:
    - id: child
      uses: ./.github/actions/leaf
      with:
        label: ${{ inputs.label }}
```

The approval covers the parent and child files. The worker checks the child directory before every call. If the first call edits a file in that directory, the second call fails. For a reviewed bundle, the worker checks the archive against the digest in the job plan. A reference in another job gives this composite no permission to call it.

Nested steps appear under their caller’s workflow step in the run view. A child can use its own inputs and the results of earlier steps in the same composite. Pass any required secrets explicitly through inputs or environment variables. Writing to `GITHUB_ENV` or `GITHUB_PATH` makes the change available to later steps, including siblings inside the composite.

Each JavaScript invocation keeps its own saved state. Eligible post hooks run in reverse order, including after a failed main step. The [live test](../backend/hosting/tests/test_actions_composite_live.py) checks state saved through both the command file and standard output.

Use literal references. The worker allows up to eight levels below the workflow action and 256 nested calls per job. A mirrored composite can run shell steps, but the validator cannot inspect further references inside its archive. Those calls fail. Upgrade the controller and supervisor together and dispatch a new run to obtain a plan with the reviewed child references.

### Approve a second private repository

The ordinary job token stays in its own repository. To share a private source commit, both repository owners must approve the same pair of commits. The consuming workflow must run at the commit in its approved definition. A matching fingerprint at a later commit is insufficient for this read.

Both repositories must be ready, private and in private mode. The source owner needs membership in the consuming repository to inspect the workflow. The consuming owner needs no membership in the source. Even when one account owns both, it must make two decisions. Use an unrestricted owner account for each decision. Review every step that can read the checked-out files. Revoking access stops further transfers. It cannot recall bytes the job has already received.

1. The source owner checks the consuming policy’s path, enabled revision, definition commit and approval fingerprint. Choose a source commit reachable from a source branch or tag.
2. Under `/api/v1/repos/SOURCE/actions/source-approvals`, POST `consumer_repo`, `policy`, `source_commit`, `workflow_commit`, `fingerprint` and `request_id`. Send all fields as strings. Use full lowercase Git commit IDs and the 64-character fingerprint. The reply identifies the pending offer.
3. The consuming owner checks the offer with GET `/api/v1/repos/CONSUMER/actions/source-approvals`. Check both repositories, owners, commits, workflow path, policy and fingerprint. POST to `/api/v1/repos/CONSUMER/actions/source-approvals/ID/accept` with the same pins, `source_repo` in place of `consumer_repo`, and a fresh `request_id`.
4. Either owner can withdraw a pending or accepted agreement. POST only `request_id` to `/api/v1/repos/REPO/actions/source-approvals/ID/revoke` under that owner’s repository. Revocation is final. Sharing again requires a new offer and acceptance.

Use a new UUID for each decision. If the reply is lost, repeat the exact request with the same UUID. This returns the recorded decision even if an owner later revoked it. Read the list again for current status. An owner can page through either repository’s list with `?before=ID`. An agreement can become stale when the policy, repository audience or owner access changes. Approval history survives revocation. Once it contains decisions, migration 0051 refuses to roll back over them.

#### Use a private source in a job

A trusted job running on a Linux pool with `gateway_only` egress and `contents: read` can use an accepted agreement. Fork jobs cannot use it. Take the origin from `GITHUB_API_URL`, keeping its scheme, host and port. Use that origin for all three paths below. Reject redirects and keep tokens in memory. Never put them in URLs, command arguments, saved Git configuration or output files.

1. POST to `/_actions/sources/SOURCE_REPO/SOURCE_COMMIT/grant` with an empty body. Use the job’s `GITHUB_TOKEN` as a bearer credential. Supply the numeric source repository ID and the exact approved source commit. The reply contains `approval_id`, `source_repo`, `source_commit`, `expires_at` and `token`. If several agreements match, issuance picks the highest eligible ID.
2. For a Git checkout, use `/_actions/sources/APPROVAL_ID/snapshot.git` as the remote. Supply the returned token as a bearer header scoped to this remote, or as the HTTP Basic password. Only the shallow `snapshot` branch is available. Check that HEAD equals the approved commit. The commit may name parents whose objects are absent.
3. For a ZIP instead, GET `/_actions/sources/APPROVAL_ID/archive` with the same source token. Verify the SHA-256 of the response body against `X-Content-SHA256`. The ZIP contains the stored regular files, including executable bits. The server refuses unsafe names, symlinks and submodules. It does not apply archive filters.

The grant lasts at most five minutes and ends no later than the parent credential or job deadline. Requests share the job’s API allowance. Loss of the live lease, authority or agreement stops reads. The server rechecks permission before returning the bytes. If the source branch moves, the approved commit stays fixed. If its objects disappear, the read fails. A replacement agreement requires a new credential.

The snapshot allows 4,096 file entries, 8 MiB per blob and 32 MiB in total. Repeated paths count separately. The commit is limited to 1 MiB and the 4,096 trees together to 8 MiB. The gateway stops a response above 64 MiB. Workers mask complete raw source tokens in logs and annotations and exclude them from published outputs and environment URLs. Avoid printing even part of a token or an encoded form.

#### Download a large file from an approved source

Git stores a small text pointer for a Git LFS file. The ZIP endpoint returns that pointer. To get the file, use the source remote’s LFS service with the same source grant. The job gateway keeps transfers on the local server.

This integration only downloads objects. The operator supplies the object under the source repository’s own `repos/ID.git/lfs/objects/aa/bb/SHA256` in the data directory. Here `aa` and `bb` are the first two and next two hexadecimal characters of the digest. Use a regular file with a single hard link and keep each object within 32 MiB. Include this directory in offline backups. No part of this read contacts an external LFS service.

The approved commit must contain a regular file with a [canonical v1 pointer](https://github.com/git-lfs/git-lfs/blob/main/docs/spec.md) naming the SHA-256 and byte count. Pointers in parent commits, symlinks and other repositories do not qualify. The server recognizes the standard three-line form without extensions. It checks the stored length and SHA-256 before releasing any bytes.

For a [download batch](https://github.com/git-lfs/git-lfs/blob/main/docs/api/batch.md), POST up to 100 objects under `snapshot.git/info/lfs/objects/batch`. Use `application/vnd.git-lfs+json` for the request and response. Fetch each authorized object with a fresh authenticated GET at the returned gateway address. Match the address to the expected agreement and object, reject redirects and verify each object’s length and digest. A batch reply alone does not establish that the file is present. A missing or corrupt file stops the download.

#### Check out private submodules in a Linux job

Copy all three files from [the local checkout action](../scripts/actions/checkout-source/) into `.github/actions/checkout-source` in the consuming repository. Review those files with the workflow. After checking out the consuming repository, add a step like this one. Replace the names, numeric repository IDs and commit with your own.

```yaml
- uses: ./.github/actions/checkout-source
  with:
    repository: supplier/source
    commit: '0123456789abcdef0123456789abcdef01234567'
    sources: |
      [
        {"repository": "supplier/source", "id": 21},
        {"repository": "supplier/library", "id": 22},
        {"repository": "supplier/leaf", "id": 23}
      ]
    path: vendored
    submodules: recursive
    lfs: 'true'
```

In this example, the top source points to `../library.git`. Its library points to `/git/supplier/leaf.git`. Both owners must approve the exact commit for each of the three sources against the consuming workflow. The job requests a short-lived grant for each checkout. The action resolves local names through the workflow’s explicit map. It never contacts a URL from `.gitmodules`.

The action writes regular files into a new top-level directory under the workspace. It removes its temporary Git repositories. Leave `submodules` off to skip gitlinks and `lfs` off to keep pointers. With LFS on, a missing, corrupt or unsupported object fails checkout. A failed checkout removes the directory it created.

Recursive checkout accepts simple `.gitmodules` sections containing only `path` and `url`. Use a sibling URL such as `../library.git` or a local path such as `/git/supplier/leaf.git`. Include one mapping per repository. External addresses, comments, extra settings, symlinks and cycles are refused. Two paths can use the same approved commit. Each counts toward the checkout limit.

The action allows three levels below the top source and 16 checkouts including the top source. Together they have 90 seconds, 4,096 file and gitlink entries and 64 MiB of file data. The byte limit counts both pointers and downloaded content. Per-source and per-object limits still apply. This local action uses the Linux job gateway. It does not install or run the upstream checkout action.

### Authority and failed admissions

Failed admissions (parse errors, unsupported keys, unapproved policies, or mismatched fingerprints) are persisted as `rejected` `ActionAttempt` rows with their diagnostics before any scheduling occurs. Changing repository grants, visibility, or disabling an active policy invalidates pending `ActionAttempt` rows immediately. Manual admissions bind the requesting token or session credential; revoking that credential invalidates the pending attempt on recheck.

### Job graph

To see which jobs depend on each other before they start, read the graph endpoint. Compare its `run_id`, `attempt_id` and `attempt_number` with the latest attempt in the run detail. If a rerun started between reads, refresh both before combining them.

The `nodes` array contains one entry per declared job or reusable workflow call, sorted by `key`. A job can have no rows yet, or several rows after its matrix expands. Each row’s `job_id` matches the same job key. The `kind` field distinguishes a `job` from a `call`. For example, a job named `build/test` inside the `build` call has `parent` set to `build`. If it depends on `build/prepare`, that key appears in `needs`. Top-level nodes have a null parent.

When `nodes` is null, the latest attempt has no recorded graph. The server never substitutes an older attempt’s graph. If the run has no attempt, both attempt fields are also null.

Each run attempt stores the workflow's job templates with their expressions unevaluated. A job is created when every job in its `needs` has finished. The control plane then evaluates its `if:` and its `strategy` with the pinned `@actions/expressions` evaluator, using the `needs` results and outputs of the finished jobs. The supervisor evaluates step conditions, `${{ }}` templates, and job `outputs` with a Python port that is checked against the same evaluator on a shared expression corpus.

- A job without a status function in its `if:` runs only when every job it depends on, directly or indirectly, succeeded. A skipped job reports `needs_not_successful`; a false condition reports `condition_false`.
- A failed job with `continue-on-error` counts as `success` in `needs.<job>.result` and does not fail the run.
- Matrix cells are expanded in key order, then `exclude` removes cells, then `include` extends matching cells or adds new ones. Each cell is its own job, named `job (value, …)`, with its own `matrix` and `strategy` context. A matrix expression error, an empty matrix, or more than 256 cells fails that job with the reason in its status.
- With `fail-fast` (the default), a failed cell cancels its unfinished siblings. `max-parallel` limits how many cells of one job hold a claim at the same time.
- A step can write up to 128 KiB to `GITHUB_OUTPUT`, including names and delimiters. For a value over 64 KiB, the worker keeps the longest complete UTF-8 prefix within 64 KiB and appends `...[truncated]`. Later keys still reach the next step. If the whole file exceeds 128 KiB or the parsed outputs exceed 385 KiB as ASCII-escaped JSON, the worker discards all file outputs from that step and reports a failure in its log.
- The supervisor sends step results, outputs, annotations and the masked log together. If the request exceeds 1 MiB, it first tries UTF-8 without escaping non-ASCII characters. If needed, it shortens the log and adds `[step output truncated]`. If the annotations cannot fit even with the log removed, it omits them and records that in the log.
- Job outputs that are undeclared, not strings, past the budget, or that contain a masked value are dropped. The supervisor keeps at most 960 KiB of outputs per job, measured as JSON-encoded, so the completion request fits the 1 MiB body limit. Matrix cell outputs merge in finish order, and an empty value never overwrites a set one.
- A job whose `needs` context (the results and outputs of the jobs it needs) exceeds 1 MiB fails with `needs_outputs_too_large` instead of being evaluated.
- A job whose evaluated strategy, with every cell's `matrix` and `strategy` values, encodes past 3 MiB fails with `graph_too_large`. This happens when many cells copy a large `needs` output. Jobs that fit on their own but not together in one evaluation wait for the next one.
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
- A call job passes secrets with `secrets: inherit`, which gives the called workflow every secret its caller can read, or with a mapping such as `DEPLOY_KEY: ${{ secrets.PROD_KEY }}`, which gives it `secrets.DEPLOY_KEY` holding the caller's `PROD_KEY`. Without `secrets:` the called workflow receives none, and a name its caller did not pass reads as an empty string, as on GitHub. Mappings resolve through each level of nesting, and a called job with an environment still reads that environment's secrets first.
- Each mapped value must be exactly `${{ secrets.NAME }}`. Validation refuses any other expression, and refuses `secrets.GITHUB_TOKEN`, because a called job already has its own token. It also refuses a call that leaves out a secret the called workflow declares `required: true` under `on.workflow_call.secrets`, or that passes a secret the called workflow does not declare. `inherit` is not checked against declarations, as on GitHub.
- Remote reusable workflows and a `strategy` matrix on a call job are not supported yet. `concurrency` on a call job, and workflow-level `concurrency` in a called workflow, are refused by validation.

### Reruns

A rerun appends a new attempt to the run once the latest attempt has finished. It uses the latest approved policy, which must still match the run's pinned workflow revision and trigger.

- A full rerun starts the whole graph again from its root jobs.
- `"jobs"` lists 1 to 256 job keys from the run detail (`build`, or `build/test` for a job inside a call). A selected call reruns every job inside it. `"failed": true` selects every job that failed or was cancelled, including a failure tolerated by `continue-on-error`, and is refused with `actions_rerun_nothing_failed` when there is none. An unknown key is refused with `actions_rerun_unknown_job`.
- The selection grows to every job that needs a selected job, directly or through a call that contains one. A job inside a call that did not run takes the whole call with it, since its jobs need the call's decision.
- Every other job is reused: its finished row from the previous attempt is copied with its status, conclusion and outputs, and `reused_from` names the row that ran. Its steps and logs are read from that row. A partial rerun needs a graph whose kept jobs all finished; otherwise it is refused with `actions_rerun_requires_full`.
- Before a partial rerun, the server checks artifacts that the selected jobs and their dependents previously downloaded from jobs you plan to reuse. If any of those artifacts expired, disappeared or became inaccessible after a repository visibility or mode change, the server returns HTTP 409 `actions_rerun_requires_full`. Include the producer in your selection or rerun the whole workflow.
- This check covers successful runtime downloads within the same run, including byte ranges, from the job's last execution. Listing an artifact or requesting a download URL does not count. The server has no record of downloads made before migration `0050`. It still checks access and expiry at download time.
- `github.actor` stays the user whose event started the run, and `github.triggering_actor` is the user who asked for the rerun. The rerun runs with the requester's credential, and both users must be able to push: the rerun is refused with `actions_rerun_actor_unauthorized` when the original actor is inactive or lost push access, and a waiting rerun is invalidated with `grant_changed` for the same reason.

Keep a backup from before migration `0050`. Once the server has recorded a download dependency, reverting the migration would discard that history. The downgrade stops and asks you to restore the backup.

### Concurrency groups

A workflow-level `concurrency` group is evaluated once, before any job of the run is created, with the run's contexts. A job-level group is evaluated per matrix cell when the cell is created, so it can also use `needs`, `matrix` and `strategy`. Groups belong to the repository and compare case-insensitively, as upstream.

- One run or job holds a group at a time. With `queue: single` (the default) at most one entry waits: a newer entry replaces the waiting one, which ends `cancelled` with `concurrency_replaced`. With `queue: max`, up to 100 entries wait and start in arrival order; one more is refused with `concurrency_queue_full`.
- With `cancel-in-progress: true`, the new entry cancels the holder (`concurrency_cancelled`) and waits. The holder keeps the group until its cleanup is proven and it has finished, so two holders of a group never overlap. Validation rejects `cancel-in-progress: true` combined with `queue: max`.
- A run waiting for its workflow group reports `waiting` with reason `concurrency_pending` and has no jobs yet; its run timeout starts when it acquires the group. A job waiting for its group cannot be claimed, and its 30-minute capacity timeout starts when it acquires the group, but the wait counts toward the run timeout. An entry still waiting after 6 hours is cancelled with `concurrency_wait_timeout`.
- A job whose group is the workflow group its own run holds would wait forever, so it is cancelled with `concurrency_deadlock`. A group expression that is empty, longer than 400 characters, or fails to evaluate fails the run or job with `concurrency_invalid`.
- The reconciler releases groups whose holder finished without releasing them, and promotes the next waiting entry.

### Artifact storage

Actions artifacts use the same private store as [native workflow artifacts](runs.md#private-workflow-artifacts). The server implements the artifact service that `upload-artifact` v4 and `download-artifact` v5 call, at artifact versions 4 and 7. Protocol tests replay their recorded requests; the original actions have not yet run against it in a guest.

- Each job receives `ACTIONS_RUNTIME_TOKEN`, valid while the job holds its claim. The actions read the run and job IDs from it, and every request must name the job's own IDs.
- Creating an artifact reserves 8 MiB, the per-file limit, because the request does not state a size. The reservation and one file count against the repository quota, together with stored native and Actions artifacts. One run attempt may hold at most 16 MiB, so at most two uploads can be open at once.
- Bytes go to a signed upload URL as one blob or as blocks. A block list must name the received blocks in order. Finalizing checks the length and SHA-256 digest against the staged bytes. For an archive, it also reads the zip directory without unpacking and refuses unsafe names, links, overlapping entries, more than 4,096 entries or more than 256 MiB of declared content. The verified file becomes read-only before its row is committed.
- Version 7, which `upload-artifact` v7 sends, also accepts one file uploaded without a zip archive (`archive: false`). The upload declares the file's media type, a lower-case `type/subtype` without parameters. The server stores it, skips the archive checks for that file and serves the type on download, so `download-artifact` v8 saves the file as is instead of unzipping it. `application/x-zip-compressed` and `application/zip-compressed` count as zip archives, because the downloader extracts them too. Version 4 accepts zip archives only. Empty files cannot be stored, so a raw upload of an empty file fails.
- Downloads always arrive as attachments that name the file, with a sandboxing `Content-Security-Policy` and `X-Content-Type-Options: nosniff`, so a browser that opens a download URL saves the bytes instead of rendering them as a page.
- An artifact name is unique among a run attempt's open uploads and stored artifacts. `overwrite: true` deletes the job's own artifact first; a job cannot delete another job's artifact. A refused archive keeps the upload open so it can be abandoned.
- A job can list and download its own artifacts and those of the jobs it needs, directly or through other needed jobs, including jobs a rerun reused while the repository visibility and mode stayed the same. After a visibility or mode change, a rerun must also rerun the jobs whose artifacts it needs. Matrix cells of the same job do not read each other's artifacts. A newer attempt's artifact hides an older one with the same name. Download URLs expire after 10 minutes and accept one byte range.
- `download-artifact` with `run-id` and `github-token` reads another run of the same repository through the REST API. The token needs `actions: read`. A run's artifacts become readable only after its latest attempt succeeded, and only to runs made under the same repository visibility and mode. Artifacts a rerun reused from before such a change are not listed; otherwise the request fails the job with `artifact_run_not_passed` or `artifact_audience_changed`. Artifacts of jobs that failed, even under `continue-on-error`, stay readable inside their own run for diagnostics but are never listed for another run.
- Every transfer URL is bound to the job credential that requested it. Each upload and download repeats that credential's checks, so cancelling the job, revoking its grants or a change of repository visibility, mode or policy stops transfers that are already signed. A download is checked again after the bytes are read.
- Actions artifacts never appear in native artifact listings, and they never carry a Hybrid space audience.
- Members list a run's artifacts at `GET /api/v1/repos/{id}/actions/runs/{run_id}/artifacts`. Each item names its attempt, job, digest and whether it can be promoted now.
- In the CLI, use `gp actions artifact list ID RUN` and `gp actions artifact download ID RUN ARTIFACT --output PATH`. Choose a new file. The [download command](../cli/README.md#download-a-yaml-actions-artifact) verifies the selected ID’s bytes before saving a private copy.
- To download one, append `/{artifact_id}/content` to that URL. Use the exact ID from the list. Two attempts can produce files with the same name. The server checks access and eligibility before and after reading the file. It verifies the byte count and SHA-256, then returns the original bytes as an attachment named `artifact-{id}`. Compare the length and `X-Content-SHA256` with the listing and verify the received bytes before using them.
- A download requires a passing latest attempt and a successful job from that attempt or one it reused. Both attempts must match the repository’s current visibility and mode. Only the newest eligible output of each name is available. A name that cannot be published as a release asset can still be downloaded. Outputs of untrusted fork runs and failed-job diagnostics stay unavailable to member downloads. An expired artifact returns 410. For 409 `artifact_not_downloadable`, check the latest run and list again.
- To publish an artifact on the web, open **Artifacts** on the Actions run and choose **Add to release**. Writers can select a release at the tested commit. Use **Older releases** if necessary. Check the tag, filename, SHA-256 and who can download the copy. Acknowledge the visibility and choose **Publish release asset**. The copy survives artifact expiry. Making the repository public later also makes that copy public.
- If you lose the reply, stay on the page and use **Retry original request**. This asks for the same copy with the same request ID, even if the artifact has since expired. **Refresh review** never submits a request to publish. Leaving the page discards the retry details.
- For [CLI promotion](../cli/README.md#promote-a-yaml-actions-artifact), use `gp actions artifact promote ID RUN ARTIFACT` with `--release`, `--filename`, `--sha256` and `--visibility`. To recover a lost reply, add the original `--request-id` and keep all other arguments and credentials unchanged. The receipt can still be recovered after the artifact expires.
- A writer copies one into a release with `POST .../artifacts/{artifact_id}/promote` (`request_id`, `release_id`, `filename`, `sha256`, `visibility`). Only an artifact another run could read is eligible: the run's latest attempt succeeded, a succeeded job of that attempt produced it or was reused for it, it is the newest artifact of its name and it has not expired. The asset keeps the artifact's name, so the name must also be a valid release filename: up to 120 ASCII letters, digits, spaces, dots, underscores or hyphens, starting with a letter or digit and not ending with a space or dot (otherwise `artifact_name_unsupported`). Its producing attempt must also have the repository's current visibility and mode, so output made while the repository was private is never published after it turns public. The release must point at the commit the run tested, and the filename, digest and visibility must match what the writer reviewed. Otherwise the request answers `artifact_not_promotable`, `source_mismatch`, `artifact_changed`, `digest_mismatch` or `visibility_changed`. The bytes are hashed again before they are copied. A name already published in the release answers `publication_exists`, and a repeated request with the same `request_id` returns the first answer.
- The reconciler closes uploads that expired (after six hours) or whose job stopped running, and deletes files that no upload or artifact owns. Actions artifacts expire with native ones.

### Dependency caches

`actions/cache` v4 and later save and restore through the cache service v2 that the server implements. The executor sets `ACTIONS_CACHE_SERVICE_V2`. Protocol tests replay the pinned client's requests; the original actions have not yet run against the service in a guest. The client uses service v2 only when `GITHUB_SERVER_URL` names `github.com`, a `*.ghe.com` host or a `*.localhost` host. With any other origin it falls back to service v1, which the server refuses.

- An entry belongs to one repository and one scope: the run's branch or tag, or `refs/pull/<n>/merge` for a pull request. A lookup searches the job's own scope, then the pull request's base branch, then the default branch; an approved fork run searches only its own scope (see [Fork pull requests](#fork-pull-requests)). Within a scope it tries the exact key, then the key as a prefix, then each restore key as a prefix, and takes the newest entry of the same version. Keys are case-sensitive.
- Runs for `push`, `schedule`, `workflow_dispatch`, `repository_dispatch`, `create`, `release` and `pull_request` save to their own scope. Other events, such as comments, reviews, `workflow_run` and `merge_group`, restore but do not save; most of them act on untrusted input. A dispatched run has no recorded branch yet, so it restores from the default branch and does not save.
- The first job to save a key and version in a scope wins. A later save of the same key and version is skipped with a warning in the job log.
- An entry holds at most 64 MiB, the server's request limit, because the client uploads archives of up to 128 MiB in a single request. Each repository has a 1 GiB budget (`GIT_PLATFORM_ACTIONS_CACHE_BYTES`) and at most 512 entries, and `GIT_PLATFORM_ACTIONS_CACHE_TOTAL_BYTES` (default 8 GiB) caps all repositories together. An upload in progress counts at the full entry limit. To make room, a save evicts the least recently used entries, skipping any restored in the last 10 minutes; if that is not enough, the save is skipped with a warning.
- A download checks the archive's SHA-256 digest before sending it. A damaged or missing archive is removed; the restore fails with a warning and the job continues without the cache. A download already in progress completes even if its entry is evicted.
- Entries not restored for 7 days expire. The reconciler closes uploads whose job stopped or that are older than six hours, and deletes files that no entry owns.
- A request to cache service v1 (`_apis/artifactcache`) is refused with `actions_cache_legacy_protocol` and fails the job.

#### Check usage and remove an entry

Open **Actions → Caches** to see repository usage and the entries on the current page. **Protected until** shows when a job’s hold ends. Use **Refresh caches** to check again after that time.

If you administer the repository, choose **Delete cache** beside an unprotected entry. Check the ID, scope, key, version and size before you choose **Confirm deletion**. If the result is uncertain, stay on the page. **Retry original request** keeps the original ID even if a newer entry with the same key appears. Leaving the page discards the request ID.

In the [CLI](../cli/README.md#inspect-and-delete-yaml-actions-caches), use `gp actions cache usage ID` for totals and `gp actions cache list ID` to find an entry. Administrators can remove the reviewed entry with `gp actions cache delete ID CACHE --confirm`. Keep the request ID from stderr in case you need to retry.

Repository members can read `GET /api/v1/repos/{id}/actions/caches`. Use `?before=ID` for the next page. The newest entries come first. Each entry shows its scope, key, version, size, last use and the times when protection ends and the entry expires. An expired entry still counts against the budget until collection. Reading this page leaves the protection deadline unchanged.

`GET /api/v1/repos/{id}/actions/caches/usage` covers all pages in this repository. It separates stored bytes and entries from reservations for uploads in progress. Each reservation holds the full entry limit. The response includes the installation limit. Other repositories’ usage and archive contents stay private.

Administrators can remove an entry by sending `POST /api/v1/repos/{id}/actions/caches/{cache_id}/delete` with only `request_id`. Use the numeric ID from the list. A save or restore protects the entry for ten minutes. If a job restored it since you checked, the server returns 409 `actions_cache_in_use`. Check the new deadline before trying again. Removing an entry can slow the next build.

If the reply is lost, repeat the same request with the same account, entry ID and request ID. The server returns the original deletion receipt even after collection. A newer entry under the same key stays intact.

### Variables

Repository variables fill the `vars` context in job `if`, `strategy`, `concurrency` and `env` (including workflow-level `env`), step `if`, `with`, `env` and `run`, and reusable workflow inputs. `runs-on` still needs a literal runner label, because the server picks the pool when it approves the workflow, before any variables are read. Repository members can read variable values, and jobs may log them in plain text. Use [secrets](#secrets) for sensitive values.

Open **Actions → Variables** to see repository variables. To see a separate list for an environment, enter its name and choose **Open environment**. The page fetches a value only when you choose **Show value**. A repository variable and an environment variable can share a name.

Administrators can create, replace or delete a variable. Check the scope and version before confirming. Changing an environment variable invalidates jobs waiting for that environment’s approval. Use **Edit as JSON string** to enter exact line endings. The editor selects this mode automatically for existing carriage returns. For example, `"first\r\nsecond\n"` keeps the carriage return and both line feeds.

If a reply is lost, **Retry original request** sends the same change with its original request ID. A successful retry can show an earlier receipt. Check the refreshed list for the latest version. If someone changed the variable before your edit was accepted, review the new version and start a fresh edit.

From the [CLI](../cli/README.md#manage-yaml-actions-variables), use `gp actions variable list 7` for metadata and `gp actions variable show 7 REGION` to read a value. Add `--environment Staging` for a specific environment. Administrators use `set` with a UTF-8 file or `delete` with explicit confirmation. Use the variable version for repository changes and the environment version for environment changes.

- Names use letters, digits and underscores, start with a letter or underscore, hold at most 128 characters and do not start with `GITHUB_`. Names are case-insensitive and are stored upper-cased, so `vars.deploy_host` and `vars.DEPLOY_HOST` read the same variable.
- A value holds 1 byte to 48 KiB. A repository holds at most 500 variables.
- Members list variables with `GET /api/v1/repos/{id}/actions/variables` and read one with `GET /api/v1/repos/{id}/actions/variables/{name}`. Administrators write with `POST /api/v1/repos/{id}/actions/variables/{name}` and `{"request_id", "value", "version"}`, where `version` is `"0"` to create the variable or its current version to replace it, and delete with `POST .../variables/{name}/delete` and `{"request_id", "version"}`. A stale version is refused with `actions_variable_conflict`, so a concurrent change is never overwritten. Versions come from one counter per repository, so they rise but skip numbers, and a variable that is deleted and created again never reuses a version the old one had. The audit log records each write by name only.
- Each run attempt copies the variables when it starts, in alphabetical order, until names and values reach 256 KiB together. Later variables are left out, as on GitHub. A change takes effect for the next run. A rerun reads the current values for the jobs that run again, while reused jobs keep the values they ran with.
- Environment variables override repository variables of the same name in jobs that name the environment; see [Environments](#environments). Owner-level variables are not available, because a workflow reads only its own repository's values.

### Secrets

Administrators store repository and environment secrets, and jobs read them through the `secrets` context. No route ever returns a stored value.

From the [CLI](../cli/README.md#manage-yaml-actions-secrets), use `gp actions secret list 7` for repository metadata. Add `--environment Staging` for environment metadata. Administrators use an unrestricted account token and confirm their username with `--confirm-account`. The CLI checks that identity before reading the new value from non-terminal standard input. Supply the original bytes again on a retry.

Open **Actions → Secrets** to list names, versions, authors and dates. The page starts with repository secrets. To work in a different scope, enter the environment name and choose **Open environment**. The same name can exist in both places. An environment secret takes precedence for jobs using that environment.

An administrator can create, replace or delete a secret. Before confirming, check the account, repository, scope, name and expected version. A change to an environment secret invalidates jobs waiting for that environment’s approval. The page checks the current account and administrator access before each submission. Use HTTPS or a loopback address for local development.

For a single line, use the masked **New secret value** field. For multiple lines, choose **Use UTF-8 file**. The file contents keep their original line endings and final newline. The page clears the input when you submit or cancel.

If the server does not confirm the change, stay on the page and choose **Retry original request**. Enter the exact original value again for a save. A different value cannot recover the saved receipt. A successful retry can describe an earlier change, so check the refreshed version before editing again.

- A job reads a secret as `secrets.NAME` or `secrets['NAME']` (case-insensitive) in step `run`, `working-directory`, `env`, `with` and `continue-on-error`, and in job `env` and `outputs`. `if:` conditions cannot read secrets; GitHub's parser refuses them at approval. Step names are shown as written and never evaluated, so a secret named there is not delivered. A composite action reads secrets only through its inputs.
- When the run is created, the server records the names each job reads. Reading the whole object (`toJSON(secrets)`), a computed name (`secrets[github.ref]`) or `secrets.*` refuses the run with `actions_secrets_dynamic`, because the job would see less than the author meant. A job reads at most 200 secrets.
- The permit that starts a job carries only those names. An environment secret overrides a repository secret of the same name. A name with no stored value reads as an empty string, as on GitHub. `secrets.GITHUB_TOKEN` is the job token. Runs from forks receive no secrets.
- If the key file is unreadable, or a value fails to decrypt, the permit is refused and the job fails with `secrets_unavailable`. An environment approval stays in place, so the job can be rerun once the key is restored. Replacing a repository secret that a waiting job reads fails that job's approval, like a change to the environment.
- The runner masks each value, and each line of a multi-line value, in logs. A step output or job output that contains a secret is dropped before it reaches the server, and so are annotation file names and positions that would show one; later steps in the job still read the step output. Step environment, the script and the working directory reach the sandbox through pipes, never through a command line that `systemd-run` writes to the journal or that `/proc` shows, and the script is never written to the host disk.
- Git Platform does not filter artifact uploads. A workflow that writes a secret to an uploaded file can disclose it. The [retention test](../backend/hosting/tests/test_actions_m7_secret_evidence.py) checks a successful job and a failed job that upload harmless reports. It looks for synthetic secret values and their individual lines in logs, annotations, outputs, diagnostics, decoded artifacts, audit records, receipts and stored data. It also checks a stopped copy of the test database and files. A full installation restore is a separate check.

- Names follow the variable rules: letters, digits and underscores, not starting with a digit or `GITHUB_`, case-insensitive and stored upper-cased. A value holds 1 byte to 48 KiB and no NUL character. A repository holds at most 100 secrets and an environment at most 100.
- Members list names, versions and update times with `GET /api/v1/repos/{id}/actions/secrets` and `GET .../environments/{name}/secrets`. Administrators write with `POST .../actions/secrets/{name}` and `{"request_id", "value", "version"}`, where `version` is `"0"` to create the secret or its current version to replace it, and delete with `POST .../secrets/{name}/delete` and `{"request_id", "version"}`. Environment secrets use `POST .../environments/{name}/secrets/{secret}` and `.../delete` with the environment's version, and each write advances that version, so jobs waiting on the environment fail and must be approved again.
- The client sends the value as plain JSON over the server's HTTPS connection. GitHub's sealed-box encryption against a repository public key is not supported.
- The server encrypts each value with AES-256-GCM under the active key of the operator's key file. The encrypted data names the repository, environment, secret name and version, so a value copied to another secret or version fails to decrypt. The audit log records names only, and a request receipt keeps only a keyed digest of the value, so a copy of the database cannot be used to test guesses.

#### Secret key file

The operator sets `GIT_PLATFORM_ACTIONS_SECRET_KEYS` to the absolute path of a JSON file outside `GIT_PLATFORM_DATA`:

```json
{"active": "2026-12", "keys": {"2026-12": "<base64 of 32 random bytes>"}}
```

The file must be a regular file (not a symlink) owned by the service account, with no group or other permissions (`chmod 600`). Key IDs hold 1 to 32 of `a-z`, `0-9` and `-`. The server reads the file on each write. Without the setting, listings and deletes still work and writes answer `503 actions_secrets_unconfigured`. A file that is missing, malformed or readable by others answers `503 actions_secrets_key_file`, and no part of it is used. Because the file lives outside the data directory, a backup of the database and repositories holds only encrypted values. Back up the key file separately: without it, the secrets cannot be recovered.

To rotate keys:

1. Add a new key to `keys` and make it `active`. New writes use it at once.
2. Run `manage.py actions_secrets rewrap`. It encrypts every secret still under an older key again under the active key, in batches of 100 (`--batch`), each committed on its own. Versions stay the same, so environment approvals stay valid. If the command stops, run it again.
3. Run `manage.py actions_secrets status`. When it shows no secret under the old key, remove that key from the file.

`status` also lists secrets whose key is no longer in the file. Those values are lost. An administrator writes each one again at its current version, which needs no decryption, or deletes it.

### Job identity tokens

The installation is an OpenID Connect issuer. A cloud provider can verify a running job's signed identity. For delivery after a job finishes, use a separate [deployment proof](#verify-a-deployment-after-the-job-finishes).

- The issuer is `{GIT_PLATFORM_HTTPS_ORIGIN}/_actions/oidc`. Without an HTTPS origin, the issuer routes answer `503 actions_oidc_unconfigured`. The issuer never claims to be GitHub, so a verifier must be configured to trust this installation explicitly.
- `GET /_actions/oidc/.well-known/openid-configuration` returns the discovery document and `GET /_actions/oidc/jwks` the public signing keys. Both are public, and both answer `503 actions_oidc_key_file` while the key file is missing or unusable, so discovery never names an issuer whose keys cannot be fetched.
- Tokens are RS256 JWTs signed with 3072- or 4096-bit RSA keys.

#### Requesting a token

A job can request tokens when its effective permissions include `id-token: write`. Approving a workflow grants that scope only when the workflow asks for `id-token: write` (`read-all` does not), and it is the one write scope an approval can grant: it lets the job prove who it is, but writes nothing to the repository. The scope is part of the approval fingerprint, so adding it to a workflow needs a new approval. Runs from forks never receive it.

- The runner sets `ACTIONS_ID_TOKEN_REQUEST_URL` and `ACTIONS_ID_TOKEN_REQUEST_TOKEN` for such a job, so `core.getIDToken()` from `@actions/core` works unchanged. The request token is masked in logs. It ends with the job and can mint at most 100 tokens.
- `GET {ACTIONS_ID_TOKEN_REQUEST_URL}&audience=AUD` with the request token as a bearer returns `{"value": TOKEN}`. The default audience is `{GIT_PLATFORM_HTTPS_ORIGIN}/{owner}`. Any other audience must be listed in `GIT_PLATFORM_ACTIONS_OIDC_AUDIENCES`, a comma-separated list such as `sts.amazonaws.com,https://deploy.example`; others are refused with `403 actions_oidc_audience`.
- Each token is valid for 5 minutes. It carries `iss`, `aud`, `sub`, `jti`, `iat`, `nbf`, `exp`, and GitHub's claim names: `repository`, `repository_id`, `repository_owner`, `repository_owner_id`, `ref`, `ref_type`, `sha`, `workflow`, `workflow_ref`, `job_workflow_ref` (the called workflow's file for a job in a reusable workflow), `run_id`, `run_number`, `run_attempt`, `actor`, `actor_id`, `event_name`, `environment` when the job has one, and `runner_environment: self-hosted`.
- Git Platform adds two claims. `job_id` is the deployment API's numeric job ID written as a string. `job` identifies the workflow job and includes its call path, such as `call/inner`. Two cells of the same matrix share `job` and have different `job_id` values.
- `ref` is the ref the run tested: `refs/pull/N/merge` for a pull request run. A manually dispatched run has no ref yet, so its `ref` is empty and its workflow refs end in `@`. `actor` is whoever triggered the run's first attempt, such as the person who pushed, and stays the same on reruns.
- `sub` follows GitHub's format: `repo:OWNER/REPO:environment:NAME` for a job with an environment, `repo:OWNER/REPO:pull_request` for a pull request event, otherwise `repo:OWNER/REPO:ref:REF`. Names can change, so verifiers should also pin `repository_id` and `repository_owner_id`.
- Finishing, cancelling or revoking the job stops new tokens at once. A token already issued stays valid until it expires. The audit log records each token by job, token ID and audience, never its value.

#### Trusting tokens from this installation

Configure the cloud provider or deployment receiver to trust this installation explicitly.

- Pin the issuer `{GIT_PLATFORM_HTTPS_ORIGIN}/_actions/oidc` and the key URL `{issuer}/jwks`. Fetch the discovery document and keys over HTTPS with certificate verification. Reject the document if either `issuer` or `jwks_uri` differs from the configured value.
- Verify the token's RS256 signature with the published key matching its `kid`. If the key is missing, refresh the JWKS once. Reject the token if the key is still missing.
- Require exact matches for the audience (`aud`) and subject (`sub`). Pin `repository_id` and `repository_owner_id` because names can change.
- To accept a specific job, check `run_id`, `run_attempt`, `job_id` and `job`. For a reusable workflow, check both the caller (`workflow_ref`) and the workflow that defines the job (`job_workflow_ref`).
- Reject a token before `nbf` or `iat`, at or after `exp`, or if its lifetime exceeds five minutes.

Cancelling a job or revoking its grants stops new tokens immediately. An issued token remains valid until it expires. If the verifier has already exchanged it for a cloud session, revoke that session at the provider. Its lifetime is independent of the token's expiry.

If a signing key is compromised, activate a replacement before removing the old key. Verifiers may accept tokens signed by the old key until they refresh the JWKS. Removing the key affects every job that used it.

#### OIDC key file

The operator sets `GIT_PLATFORM_ACTIONS_OIDC_KEYS` to the absolute path of a JSON file outside `GIT_PLATFORM_DATA`, `{"active": KID, "keys": {KID: PEM}}`, where each value is an unencrypted PKCS#8 RSA private key. The file follows the rules of the secret key file: a regular file owned by the service account with no group or other permissions, read on each use, refused whole when malformed (`503 actions_oidc_key_file`), and holding at most 4 keys. Back it up separately from the data directory.

`manage.py actions_oidc` manages the file without showing key material:

- `add KID` generates a 3072-bit key. It becomes active only when it is the first key in the file.
- `activate KID` makes a key sign new tokens.
- `remove KID` drops a key that is not active.
- `status` prints the key IDs, the active key and each key's RFC 7638 thumbprint.

Changes take a lock on `.NAME.lock` beside the key file, so commands run at the same time apply one after another; a command that waits more than 30 seconds gives up without changing anything. A failed write names the step that failed but not the path. If it failed after the new file was already in place, the message says so: run `status` before retrying.

To rotate keys, `add` a new key, wait until verifiers have refreshed their copy of the JWKS, `activate` it, then `remove` the old key once the last token it signed has expired. Removing a key invalidates its tokens as soon as verifiers refresh the JWKS.

### Environments

A job that names an environment with `environment: production` or `environment: {name: production}` must satisfy that environment’s rules before a runner can claim it. Use a literal name. Validation reports expressions and `environment` on a reusable workflow call as unsupported. The map form also takes `url` and `deployment` (see Deployment records below).

Open **Actions → Environments** to inspect an environment’s version, reviewers, wait timer, branch and tag rules, and deployment receiver. Repository administrators can create an environment or choose **Edit rules**. **Review change** shows the complete replacement. Saving a change fails jobs still waiting for approval. **Delete environment** also removes the environment’s variables and secrets.

For a timer or reviewer change, leave **Keep saved revision** selected. If the operator has changed the destination, check the new settings with them before choosing **Use current settings** and entering the destination name again. **Remove receiver** clears the binding.

With [gp](../cli/README.md#manage-yaml-actions-environments), members can run `gp actions environment list ID` and `gp actions environment show ID NAME`. Administrators can use `set` to replace the rules or `delete` to remove the environment. Both commands require the reviewed version and `--confirm`. For a save, omit the receiver to keep the existing binding, use `--receiver NAME` to select the current operator revision or `--clear-receiver` to remove it.

If the reply is lost, stay on the page and choose **Retry original request**. A retry can return the receipt for an earlier version even after another administrator has edited the rules. Check the refreshed list for the current version.

- Names use letters, digits, `.`, `_` and `-`, hold at most 255 characters and are not made of dots alone. They compare case-insensitively. A repository holds at most 100 environments.
- Members list environments with `GET /api/v1/repos/{id}/actions/environments` and read one with `GET .../environments/{name}`. Administrators write with `POST .../environments/{name}` and `{"request_id", "version", "reviewers", "wait_timer", "branch_policy", "patterns"}`, and delete with `POST .../environments/{name}/delete` and `{"request_id", "version"}`. `version` works as for variables and draws from the same per-repository counter. `reviewers` is a comma-separated list of up to 6 usernames, each a member of the repository. `wait_timer` is a number of minutes from 0 to 43,200. `branch_policy` is `all`, `protected` or `selected`; `selected` takes newline-separated `patterns` such as `branch:release/*` or `tag:v*`, at most 50. In a pattern `*` matches within one path segment, `**` matches across segments and `?` matches one character. The audit log records each write and decision.
- Unlike GitHub, a run cannot create an environment by naming it. A job naming an unknown environment fails with `environment_unknown`, and one whose ref the branch policy does not admit fails with `environment_branch_denied`. A manually dispatched run has no ref, so only environments with the `all` policy admit it. The `protected` policy admits only branches with a protected merge policy.
- A job behind reviewers or a wait timer waits with reason `environment_pending`. The timer starts when the job becomes ready, alongside the review. Any one listed reviewer can approve. The person who started the run cannot approve or reject it, and there is no administrator override.
- `GET /api/v1/repos/{id}/actions/runs/{run_id}/pending_deployments` lists the latest attempt's jobs waiting for review, each with an `id` and `current_user_can_approve` for the caller. `POST` with `{"request_id", "environments", "gates", "state", "comment"}` decides them: `environments` is a comma-separated list of names, `gates` is a comma-separated list of the `id`s the reviewer was shown for those environments, `state` is `approved` or `rejected`, and the comment holds at most 1,000 characters. If the pending jobs in those environments no longer match `gates` exactly, the decision is refused with HTTP 409 and nothing is decided: `actions_environment_not_pending` when a named environment has no pending job left, and `actions_deployments_changed` when its pending jobs differ, for example because the run was rerun or another matrix cell arrived. A rejection fails the job with `environment_rejected`, and `fail-fast` cancels the other cells of a matrix as usual. The response lists each gate's outcome.
- An approval binds to the run, the attempt, the job and the environment's version. Changing or deleting the environment fails every job still waiting on it with `environment_approval_invalidated`. Before a runner starts the job, and again before it issues the job's credentials, the server checks that the approval still holds: the environment is unchanged, its branch policy still admits the ref, and the approving reviewer is still listed and still a member.
- A pending approval expires after 30 days with `environment_approval_expired`, also when a decision arrives after that moment but before the reconciler has run. Waiting for approval does not count against the run timeout or the capacity wait: both start again when the environment releases the job. A job that also waits for a job-level concurrency group still leaves that group's queue after the group's own 6-hour wait limit. A rerun needs a new approval.
- Environment variables reach only jobs that name the environment, and only where the job runs on the runner: job `env` and every step field, where they override repository variables of the same name. Job `if`, `runs-on`, `strategy` and `concurrency` are evaluated by the server before the job reaches its environment, so they read repository variables only. Names and values follow the repository-variable rules. An environment holds at most 100 variables and 256 KiB of names and values together, separate from the repository's 256 KiB.
- Members list an environment's variables with `GET .../environments/{name}/variables` (names and sizes) and read one with `GET .../variables/{variable}`. Administrators write with `POST .../variables/{variable}` and `{"request_id", "value", "version"}`, and delete with `POST .../variables/{variable}/delete` and `{"request_id", "version"}`, where `version` is the environment's current version. Every write gives the environment a new version, returned in the response, so it fails the jobs waiting on the environment like a rule change. A job reads the values of the environment version its wait started at, even if the environment changes later. The audit log records environment and variable names only.
- **Deployment records.** Each job that names an environment records one deployment when it reaches its environment, unless it sets `deployment: false`, which keeps the rules and variables and records nothing. `deployment` takes a literal `true` or `false`; an expression is reported as unsupported. The record holds the environment and the version the wait started at, the run's commit and ref, the person who started the attempt, and the reviewer who decided it. These fields never change. Only the URL is added later.
- The URL comes from `url`, a literal or an expression that the runner evaluates after the job's steps, like job outputs, so it can read `steps`, `needs`, `vars`, `env` and the other contexts. The server keeps it only if the job ends in success or failure and the value is an `https://` URL with a host, or `http://` on `localhost` or `127.0.0.1` followed by nothing, a port or a path. The scheme and loopback host must be lowercase, and the URL holds at most 512 characters with no spaces or control characters. Any other value, or one that would reveal a masked secret, leaves the URL empty.
- Members list deployments with `GET /api/v1/repos/{id}/actions/deployments`, newest first, optionally with `environment` (matched case-insensitively) and `before`, and read one with `GET .../deployments/{deployment_id}`. Each status in its history has a `state`, `description`, `environment_url`, `log_url`, time and `source`. The server derives its own statuses from the gate and the job: `waiting` while reviewers or a timer hold the job (`queued` straight away when nothing does), `queued` once released, `in_progress` when a runner starts it, then `success`, `failure` (with the reason, for example `environment_rejected`) or `error` for a cancelled job. A deployment becomes active when its receiver accepts it, or when its job succeeds if it has no receiver. At that point the previous active deployment in that environment becomes `inactive`. A pending, rejected or stopped request leaves the active deployment in place. A release is shown only if it happened before the job ended: a job cancelled during its timer ends with `error` and never shows `queued`.
- A job whose token has `deployments: write` can add statuses to its own run's deployments through `POST /repos/{owner}/{repo}/deployments/{id}/statuses`. The environment always comes from the deployment, and `log_url` or `target_url` must pass the same URL check. Statuses for another run's deployment, or an unknown one, fail with HTTP 404 and are recorded as compatibility failures. Repository policy currently caps job tokens at `deployments: read`, so this path stays closed until an operator raises that ceiling.

#### Inspect deployment history

Open **Actions → Deployments** and filter by environment name. Select a deployment ID to see its commit, original run attempt, job, reviewer and approval digest. **Back to deployments** returns to the filtered page. The run link opens the latest attempt, which may be newer.

Check **Job outcome** and **Receiver delivery** separately. A job can succeed while the receiver request is pending or rejected. **Status history** labels each entry with its source. A job’s own progress report does not decide the outcome. The receiver section lists each delivery attempt, the number of ledger checks and the latest answer for that attempt. An administrator’s resolution includes the account and comment. Opening this page never contacts the receiver.

In gp, run `gp actions deployment list 7 --environment Production` to find the deployment ID, then `gp actions deployment show 7 42` to inspect deployment 42 in repository 7. The terminal shows the last 40 statuses. Use `gp --json actions deployment show 7 42` for the full history.

For reviews, use `gp actions deployment pending 7 81` with the repository and run IDs. Use the gate IDs from that response with `gp actions deployment approve` or `reject`. A gate identifies a waiting job. A deployment ID identifies a history record. A job can need review even when it creates no deployment.

#### Deployment receivers

A deployment receiver performs the deployment after a job succeeds. The installation records a signed delivery for each successful deployment and sends requests in order within each environment.

Use a disposable receiver for testing. If the receiver acts but its reply is lost, the environment stays on hold until the receiver's ledger answers for the request or an administrator records the outcome. Restoring an older database cannot undo a deployment and may cause the receiver to see the same request again.

- Choose an operator [destination](integrations.md#selecting-a-destination) without an extension manifest. Current extension manifests restrict delivery to events that exclude `deployment.requested`. Administrators set the optional `receiver` field on `POST .../environments/{name}`. A destination name selects it, `""` clears it, and leaving the field out keeps the current receiver. An unknown name is refused with HTTP 400, and a missing or invalid destination file with HTTP 409 `actions_receiver_unavailable`. `GET .../environments/{name}` returns the name as `receiver`.
- Setting the receiver gives the environment a new version, like any rule change. The environment records the destination's generation and revision with the name, and each job keeps the receiver of the environment version its wait started at. A change to that environment or its destination stops the unsent request.
- When a job with a deployment record succeeds in an environment with a receiver, the same database transaction that records the success writes one request. A job with `deployment: false`, a failed or cancelled job, and an environment without a receiver write none. The fixed JSON body includes `event` (`deployment.requested`), `deployment_id`, `repository` (`id` and `owner/name`), `environment`, `commit`, `ref`, `run_id`, `attempt`, `job`, and `artifacts`, the `name`, `digest` and `size` of each artifact the job finished uploading.
- The operator sends requests with `manage.py deliver_deployments REPO_ID [--limit N]` (default 10, at most 50) on a process with `GIT_PLATFORM_DELIVERY=1`. The web server never sends. Each request uses the destination's key and the headers described for [event deliveries](integrations.md), with the deployment ID as `X-GP-Delivery`, so the receiver can deduplicate by it. One run takes a per-repository lock, finishes within about 60 seconds and gives each send its full 10 seconds. A missing or invalid destination file pauses sending with an error and consumes nothing.
- Before sending, the command checks the recorded destination, the environment version, the approval and reviewer, the run's authority and the listed artifacts. A cancellation request stops delivery even while another job is still running. Expired or purged artifacts also stop delivery. The request records the reason as `receiver_changed`, `environment_changed`, `run_stopped`, `authority_revoked` or `artifact_unavailable` and releases the hold.
- A 2xx answer accepts a request and a 4xx other than 408 or 429 rejects it. A 3xx, 408, 429 or 5xx answer, a timeout, a transport error, or a command that stopped mid-send leaves it `unresolved`, because the receiver may already have acted. Nothing is sent again without the receiver's confirmation that it never recorded the request.
- When an unresolved request gets its turn, `deliver_deployments` asks the receiver for its status with a signed `GET {path}/{deployment_id}` to the same pinned address. The signature uses the same headers and key as a send, over an empty body, and does not cover the method, so the receiver must check that a signed request with an empty body is a `GET` before answering it as a query. The receiver answers from its own ledger:
  - `200` with a JSON body such as `{"state": "accepted"}` or `{"state": "rejected"}` settles the request. The body must declare its `Content-Length` and stay within 1 KiB. Duplicate fields invalidate the answer. Other fields are ignored.
  - `404` means the receiver never recorded the request. The command sends the same body under the same `X-GP-Delivery` again, after the same checks as the first send, and then counts another attempt. If those checks fail, for example because the run was cancelled or its author lost access, the request stops unsent with the reason and releases the hold.
  - Any other answer, a `200` without a readable state, a timeout or a transport error keeps the request unresolved, and the next run asks again.
- A request gets at most 4 attempts. After the fourth, the command keeps asking, but only a `200` from the ledger or an administrator settles it. If the recorded destination changed or disappeared, the command asks nothing and the hold stays until the operator restores the destination.
- Each environment's oldest open request goes first and later ones wait behind it. Each environment gets at most one turn per run. The command considers the oldest open requests in order of their last check or send, using the creation time for requests it has never sent. `--limit` counts sends, including repeated ones. The command prints the number of sends and of receiver checks.
- After the fourth attempt, an administrator records the outcome with `POST .../actions/deployments/{deployment_id}/resolve` and the fields `request_id`, `state` (`accepted` or `rejected`), `comment` (1 to 1,000 characters) and `attempts` (`"4"`). The decision is audited, replays by `request_id` like other writes, and releases the hold. A request that is not unresolved after its fourth attempt, including one the ledger settled in the meantime, answers HTTP 409 `actions_deployment_not_resolvable`. Check the receiver's own records before you resolve: the installation cannot tell whether the receiver acted.
- Until a request is accepted, rejected or stopped, later jobs naming the environment wait, matched by name case-insensitively, also after the environment is deleted and created again. A job that a runner had already claimed when an earlier request appeared fails before it starts, with `environment_receiver_unresolved`. Its approval is not marked invalid, and a rerun waits behind the open request like a new job. The hold does not count against the wait for a runner. The overall run deadline still applies.
- Members see the request on `GET .../actions/deployments/{deployment_id}` as `request`: the receiver's name, `state`, stop `reason`, `attempt_count` and `attempt_limit`, `resolvable`, an administrator's `resolution`, and each attempt with its send `outcome` and `http_status` and the receiver's latest ledger answer (`check_outcome`, `check_status`, `checked_at` and the number of `checks`). Only the latest answer per attempt is kept. The listing adds `receiver_state`. The status history gains `pending` when the request is written and `success`, `failure` or `error` when it is accepted, rejected or stopped. The destination's address, path and key are never shown.
- Database triggers preserve the request body, attempt history and any resolution. Requests have no listing of their own; each one appears on its deployment.

#### Verify a deployment after the job finishes

Delivery can happen hours after the job releases its credentials. A deployment proof tells the receiver which job succeeded and that the installation authorized this specific POST at the time of signing. It carries no permission to act as the job. A policy change after signing cannot recall a proof that is already in transit.

To opt in, set `GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS` on the delivery worker to an absolute path outside the data directory. Set `GIT_PLATFORM_HTTPS_ORIGIN` to the installation's HTTPS origin. Use a private directory owned by the service account and a key file with mode `0600`. Back up the file separately from the data directory and the OIDC keys. Never reuse an OIDC signing key.

If the delivery worker also has `GIT_PLATFORM_ACTIONS_OIDC_KEYS` set, it must be able to read that file. Signing and public key export stop if the worker cannot check the two files or finds a shared key, even under different IDs. Both rotation commands refuse to modify a file configured for both purposes. With separate files, you can rotate out a shared key. If the services have separate configurations, compare their public key thumbprints before activation. The OIDC issuer needs no access to the deployment keys.

Run these commands from `backend/` as the service account. The first key becomes active immediately.

```bash
python manage.py actions_deployment_keys add deploy-1
python manage.py actions_deployment_keys status
python manage.py actions_deployment_keys jwks
```

Give the receiver the public key set from `jwks` through a trusted channel. Pin the issuer, receiver URL, permitted repository IDs, workflow paths, source revisions and environments there. Ignore key URLs supplied by a request. To rotate keys, use the same command with these arguments.

1. Run `add deploy-2` and distribute the updated `jwks` to every receiver.
2. Once all receivers trust both public keys, run `activate deploy-2`.
3. Keep the first public key available until its last proof expires. Run `remove deploy-1` and distribute the updated `jwks` again.

Settle pending deliveries before changing the destination. Add `"deployment_proof": true` to its entry in `GIT_PLATFORM_DESTINATIONS`, advance its generation and save the environment with that receiver again. This changes the destination revision, including for subscriptions that share the destination. A dedicated destination avoids changing those subscriptions. Omitting the field keeps existing HMAC-only delivery. Configure both ends to require proofs before enabling delivery. Missing keys or a signing failure must never cause a fallback to HMAC alone.

For a deployment POST, check the following before acting.

1. Require the existing [HMAC and timestamp](integrations.md#delivering-an-event) and one `X-GP-Deployment-Proof` header. Verify the compact JWT with the trusted deployment public key selected by `kid`. Require `alg=RS256` and `typ=gp-deployment+jwt`. Reject malformed or duplicate fields and unknown keys.
2. Require `iss` to equal the configured origin followed by `/_actions/deployments` and `aud` to equal the destination HTTPS URL including the path. Require a nonempty proof ID (`jti`) and integer Unix seconds with `iat == nbf <= now < exp` and `exp == iat + 60`.
3. Match `method` and `path` to the received POST. Compare `body_sha256` with the lowercase SHA-256 hex digest of the received bytes before parsing or reformatting JSON. Match `deployment_id` to both the body and `X-GP-Delivery`. Check `repository_id`, `run_id`, `attempt`, `job`, `commit` and `environment` against the body. Enforce the receiver's policy on these values and on `workflow` and `job_workflow`, the caller and executing workflow paths. The integer `job_id` identifies the exact job row, including a single matrix cell.
4. Durably reserve the pair `(iss, deployment_id)` with the body digest before acting. For the same digest, return the recorded outcome without repeating the effect. Reject a different digest for that pair. If the outcome is still uncertain, return a temporary error and keep the reservation. Use 404 on a ledger query only when the receiver knows that no effect took place.

A ledger GET remains a signed, empty, read-only request. It requires no deployment proof. After a confirmed absence the sender repeats its authorization checks, signs a new proof and sends the original request bytes. The deployment ID stays fixed. Returning the saved result for a duplicate must remain safe even when the proof ID changes. The [local receiver test](../backend/hosting/tests/test_actions_m7_deployment_receiver.py) exercises this sequence with a disposable TLS endpoint.

When signing fails, `deliver_deployments` continues serving other environments and exits with an error and delivery counts. The affected request keeps its place without spending an attempt. Correct the configuration and run the command again. If the previous POST had an uncertain outcome, the worker checks the ledger again before resending.

### Required Actions jobs

A protected branch rule can require jobs from Actions workflows, in addition to manual checks and native required workflows. A pull request into that branch is blocked with `checks_required` until every required job has succeeded for its current base and head.

To see what is blocking a pull request, open **Review and merge** and find **Required Actions jobs**. Repository members can see the workflow path, job key, result and any reason the server reported. Expand the cell count to check each matrix result. Choose **Run ID** to [inspect the run](#inspect-a-workflow-run). Compare the observed attempt with the latest one on the run page, since someone may have rerun it.

While the queue tests a merge candidate, **Queue candidate** shows its commit, ref and results separately. A job can pass on the pull request and fail on the candidate. If the candidate event is still pending, there may be no run to open yet. Choose **Refresh review** to check again.

As a repository administrator, open **Actions → Required jobs**, enter the branch name and choose **Load rule**. Check the version, job list and queue setting before editing.

1. Choose **Add required jobs** or **Edit required jobs**. Enter each workflow path and job ID separately. For example, if `.github/workflows/ci.yml` calls a workflow from job `call` and the called workflow defines job `build`, enter `.github/workflows/ci.yml` and `call/build`.
2. Choose whether queued merges must pass the jobs again. **Review change** shows which jobs you’re adding, keeping and removing. **Replace required jobs** saves the entire list. The page skips identical changes.
3. To remove all Actions requirements, choose **Clear required jobs** on the current rule and confirm. This also turns off Actions queue checks. Other branch settings, including queue-only merging, stay in place.

If someone changes the rule while you edit, compare your draft with the new rule. **Continue with version N** keeps your rows and asks you to choose the queue setting again. You can also discard the draft.

If the result is unknown, stay on the page and choose **Retry change request** when the server is available. The retry uses the original request ID. Its receipt can describe an earlier version even when **Current rule** already shows a later edit. Leaving the page loses the retry, so reload the rule before making another change.

- Administrators can [replace or clear required jobs with gp](../cli/README.md#change-required-actions-jobs). The API reads the list with `GET /api/v1/repos/{id}/actions/required_jobs?branch=main`. To replace it, send `request_id`, `branch`, `version`, `jobs` and `queue` as strings to `POST .../required_jobs`. Use up to 16 distinct `path:job` lines, such as `.github/workflows/ci.yml:test`. Set `queue` to `"true"` or `"false"`. To clear the list, send an empty `jobs` string and `"false"` for `queue`.
- The merge policy and required jobs share the branch rule's version. A change advances the version and creates an audit entry. An identical selection keeps the version. The server rejects stale edits with `policy_changed`.
- Only a protected branch can hold the list, and each path needs an enabled, approved policy that runs on `pull_request`. Protection cannot be removed while the list is not empty.
- A job ID is the stable key from the workflow (for a job in a called workflow, `call/inner`). Every matrix cell of the job must succeed. The evidence must come from the latest attempt of the newest `pull_request` run for the pull request's current generation whose test merge was built from exactly the current base and head, admitted under the path's current policy, and the run must have tested that exact merge. A rerun of that run counts once it finishes; a partial rerun's copied jobs count only if they ran under the current policy.
- Anything else blocks: no run for the current pair, a pending or queued attempt (also a partial rerun still running), a cancelled attempt or one left for recovery, a job the run did not plan, a skipped or cancelled cell, a failure (also one that `continue-on-error` tolerated), a result stored without job authority, a disabled policy, or a policy approved after the run. This also holds while Actions execution is turned off.
- Manual check reports, branch runs, dispatches and native workflows with the same name never satisfy an Actions requirement. The merge check reads the same rule again right before the merge is published.
- The review summary shows only the generic `checks_required` blocker. Members can see which jobs are missing at `GET /api/v1/repos/{id}/pulls/{number}/required_jobs`, which returns the pull request's generation and revision and one item per required job with its `status`, `reason`, run, attempt and cell states.

### Queue checks (`merge_group`)

A branch rule that merges only through the queue can also require its Actions jobs to pass on the exact commit the queue is about to publish. GitHub calls this event `merge_group`.

- Administrators turn this on with `"queue": "true"` in the same `POST .../required_jobs` request; the field is required and `GET` returns it. It needs a queue-only rule, at least one required job, and an enabled, approved policy for each path that runs on `merge_group`. Hybrid repositories are refused for now. While queue checks are on, the rule cannot be switched to allow immediate merges.
- When the oldest waiting entry for a branch has passing pull request evidence, the merge command builds its merge commit once, with the pull request's method, and records it as the entry's candidate. The candidate holds the base, head, tree and commit, the rule version, and a private ref that keeps the commit reachable until the checks end. The entry stays waiting.
- In the same step the server captures a `merge_group` event with action `checks_requested`. Its ref is `refs/heads/gh-readonly-queue/<base>/pr-<number>-<head>`, so `github.ref` is that name and `github.sha` is the candidate commit; checkout fetches it like a branch. In that job's checkout view the name always points at the candidate, and a branch with the same name or a conflicting path (such as `gh-readonly-queue/main`) is left out. The payload's `merge_group` object holds `head_sha`, `head_ref`, `base_sha` and `base_ref`. `types` accepts only `checks_requested`, `branches` and `branches-ignore` match the base branch, and path filters do not apply. A run that its filters exclude counts as a missing job.
- Required jobs are judged as for pull requests, using the newest `merge_group` run for the candidate's event that tested the candidate commit. While a job is pending the entry keeps its place and the command moves on to other branches; later entries for the same branch wait behind it. When every job has passed, the command checks the reviews, pull request evidence, credential and rule again and publishes the tested commit itself. It does not merge again.
- The entry is blocked when a required job fails or is missing, when the base or head moves, or when the rule changes during the checks, including when queue checks or the required jobs are removed. Cancelling or blocking the entry ends its candidate, and the private ref is deleted on the next reconciliation. Publishing a queued entry under such a rule without its matching candidate is refused by the database. Submitting again builds a new candidate.
- `GET /api/v1/repos/{id}/pulls/{number}/required_jobs` adds a `queue` object while a candidate is under test: the attempt, the candidate commit, its ref and one item per required job.
- `merge_group` runs restore caches from their own ref and the default branch and never save. Queue entries for fork pull requests are blocked, and batches of several pull requests in one candidate are not supported yet.

### Fork pull requests

A fork pull request's own events never start a run. A member who may push, other than the pull request's author, reviews the revision the fork published and approves it. The approval starts one `pull_request` run of that revision as an untrusted run. A new revision needs a new approval.

- Members list approvals with `GET /api/v1/repos/{id}/pulls/{number}/actions/fork_approvals`, newest first. Writers approve with `POST` and `{"request_id", "generation", "head_oid"}`, naming the revision they reviewed: the pull request's `fork.generation` and `fork.head_oid`. The request is refused with `revision_changed` when the fork has published another revision since, `not_a_fork` for a branch pull request, `pull_closed` for a closed one, and HTTP 403 for the author. The audit log records each approval.
- The approval captures a `pull_request` event with the revision's action: `opened` for the first revision, `synchronize` for later ones. The run tests the approved head merged into the base branch as it stands when the event is processed. If the fork publishes another revision or the pull request is closed first, the event starts nothing. Other events of a fork pull request, such as `closed` or a new revision, are recorded with `fork_event_held` or `fork_approval_required` and start nothing.
- An untrusted run's jobs run only on pools an operator enrolled with `trust_class` `isolated`, and nothing else runs on those pools. Without an enabled isolated pool for the job's label, the run is recorded but never planned: its attempt stays `pending` with reason `execution_disabled_m1`, as for any event run that no pool can take.
- Its token has `contents: read` and nothing else, whatever the workflow requests. The `vars` context is empty. A job that names an environment fails with `environment_fork_refused`, without a review, deployment record or environment variables.
- Its jobs read their own run's artifacts as usual. Other runs cannot read them (`artifact_untrusted_producer`), and they are never promotable to a release. Its caches read and save only the pull request's `refs/pull/<n>/merge` scope. They never restore base or default branch entries, which trusted runs saved, and branch runs never restore theirs.
- `github.actor` is the member who approved the revision. A rerun stays untrusted and on isolated pools and needs no new approval, but it is refused with `actions_rerun_actor_unauthorized` while that member is inactive or cannot push.
- A succeeded approved run counts as required-job evidence for the pull request's current base and head, like a branch pull request's run.
- `pull_request_target` stays held. A `workflow_run` run that an untrusted run triggers uses the default branch's workflow and runs as a trusted run, as on GitHub. Unlike on GitHub, it cannot read the untrusted run's artifacts.
