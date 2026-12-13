# Workflow and runner contract

An owner publishes a test definition once. A writer can request it on a specific
branch tip or open same-repository PR. [PRs from forks](community.md)
are excluded from automatic and manual runs. Required runner checks
remain unsatisfied on these PRs. An operator runs the queue in a bounded Linux
sandbox. A new PR attempt blocks a required check immediately. Failing
to start the sandbox cannot turn into a passing check.

Use the existing /api/v1 prefix. R means /repos/{id}, A means R/automation,
P means R/pulls/{number}. Preserve [identity](identity.md), [collaboration
receipts](collaboration.md) and [merge guarantees](landing.md). JSON
POST fields are strings. Include request_id on every mutation except
credential operations. Only the nested definition uses native JSON
types inside a string. Reject unknown or repeated keys and noncanonical
UUIDs. Use positive decimal IDs of up to 18 digits, lowercase full SHA-1
commit IDs and UTC timestamps as before. Successful responses use 200.
Pages are {items,next}, up to 50 rows newest ID first. Use optional
exclusive before. Return null for next on the last page.

## Authority and lifetime

All automation reads require membership. Scoped repository credentials
retain their normal read and write ceiling. Repository and PR reads by
visitors must never fetch private automation data. Unrestricted owners
control workflows and requirements. Writers can dispatch, rerun and
cancel. Current rights apply before any target lookup and receipt replay.
Keep private repository and public visitor errors as in the automation
proposal. A missing in-repository target gets 404 not_found.

Authorize the original operation again under the final SQL write lock.
Bind receipts to the full request path and canonical fields. The original
authorized replay precedes version, state, grant-to-run and tip checks.
Do not repeat an external effect. Capture visibility_version before
reading Git. Compare it after fresh authorization inside the transaction.
Use 503 service_unavailable on an intervening visibility change.
Acquire the existing repository writer lock before SQL whenever checking
or publishing a source pin. Keep transactions short and free of Git I/O.
Use the same lock for publishing and disabling definitions, edits to
requirements, new admissions and terminal results. Follow the merge
writer's reconciliation and recovery rules for changes affecting
publication. A worker must still stop its processes and clean up when
publication is blocked. Never expose a success until it can be committed
under the lock. Acquire the execution lock before the writer lock when
both are needed. HTTP handlers never acquire the execution lock.

Migration 0009 follows 0008. Preserve all existing SQL guards. Protect
repository identity, immutable revisions, input pins, foreign keys,
unique dispatch keys, receipt ownership and terminal status in SQL.
Allow reversal only before automation history or credentials exist.
Disable execution by default. Require GIT_PLATFORM_RUNNER=1 for operator
execution. No request handler may start a job. Control execution through
the worker command, independently of the web process.

## Publishing workflows

A name matches [a-z0-9][a-z0-9_-]{0,31}. Each repository has at most
32 names. Each name has one latest revision. Publishing requires the
expected latest version, 0 for a new name. Success appends version + 1.
Disabling creates a new disabled version with the same definition.
Old IDs remain readable and cannot be dispatched directly. To re-enable,
publish a new version. A stale or superseded version gets 409
workflow_changed. Dispatching or disabling an inactive latest definition,
including a caller blocked by a dependency, gets 409 workflow_disabled.
Publishing and validating a replacement remain available.

- GET A/workflows returns {items} with the latest version per name,
  sorted by name. A Workflow is {id,name,version,enabled,author,
  created_at,definition,expanded,next_at}. The definition is a JSON
  object in responses. Expanded is an array of command steps. Next_at
  is the next UTC schedule boundary only on the latest enabled revision
  with the schedule trigger. Return null on every other version.
- GET A/workflows/{id} returns one Workflow. GET A/workflows/{id}/history
  pages versions of that name.
- POST A/workflows/validate accepts {name,version,definition} without
  request_id. This owner-only read returns {expanded} with the same
  authentication and session CSRF rules as publication. Check the name,
  expected version, 32-name cap and dependencies exactly as for publish.
  A 33rd name gets 413 limit_exceeded. Validation reserves nothing.
  POST A/workflows takes the same inputs plus request_id. Revalidate
  the complete definition before publishing. Return {id} for the new
  revision. POST A/workflows/{id}/disable requires only request_id,
  returns {id} for the disabled revision. Audit both changes.

The definition requires {branch,triggers,interval,steps}. Use a valid
branch name up to 255 UTF-8 bytes. This sets the target for branch runs
and the base for PR runs. The branch can be missing when configuring
the workflow. Triggers is a unique array drawn from manual, external,
branch, pull and schedule. An empty list creates a reusable definition
only. Interval is integer minutes from 5 to 10,080 for schedule and
zero otherwise. Anyone with dispatch rights can manually request a
pull check when pull is enabled. Manual is for a branch run.

A step is either a command with {name,argv,seconds} and an optional
[artifact](#private-workflow-artifacts), or {uses}. A command name follows
the workflow name grammar. Argv is a nonempty array of up to 32 strings
of at most 512 UTF-8 bytes each, without NUL. Use an absolute executable
under /usr/bin, without path traversal. Seconds is an integer from 1
to 60. Uses is the positive integer ID of an already published,
enabled revision in this repository with an empty triggers list.
A triggered revision cannot be reused. Expand steps in place. Only
the outer definition selects the branch and triggers. Require 1–8
expanded commands, unique names after expansion,
at most four levels of inclusion, no cycles and at most 120 seconds
total. Apply a 16 KiB UTF-8 limit independently to the raw definition
string including whitespace, its compact JSON and the compact expanded
steps array. Compact JSON uses no optional whitespace and preserves
Unicode. Reject duplicate keys, booleans in integer fields and nonfinite
numbers. Use 400 invalid_input for invalid definitions and 413 limit_exceeded
for size or count overflow.

A newer published version of a dependency leaves existing callers
pinned. Disabling its name invalidates every active caller that uses it,
including transitive dependencies. Publishing a new version must never
silently restore a disabled revision. Require callers to republish with
a valid dependency. Expose enabled=false for a blocked caller as well
as a disabled workflow. A revision is effectively enabled if it was
published enabled, no later version of its name disables it and all
pinned dependencies pass that same test. Derive this from immutable
history. Supersession alone permits reuse of an earlier enabled revision.
Never treat a disabled run as a passing requirement.

## Admission and observation

A manual branch POST A/workflows/{id}/dispatch accepts {oid,request_id}.
An open PR POST P/runs accepts {workflow_id,generation,base_oid,head_oid,
request_id}. Use current tip pins and the existing PR generation. Return
{id} for the run. Reject a moved tip or generation with 409 revision_changed,
a missing branch with 404 ref_not_found and an unavailable PR comparison
with 409 comparison_unavailable. A closed PR, wrong trigger or incompatible
target gets 409 run_unavailable. Count all nonterminal runs toward the
64-run repository cap. Reject additional work with 413 limit_exceeded
before any new receipt. A SQL constraint permits at most one run in
running, cancelling or recovery_required per repository, combined.

POST A/runs/{id}/rerun creates another run on exactly the same source
and workflow revision, only after a terminal result. Require request_id.
Every branch rerun requires the manual trigger, including observed,
scheduled and external originals. A PR rerun requires the pull trigger.
Require the current revision (409 workflow_changed if superseded)
and enabled dependencies (409 workflow_disabled if disabled or blocked).
Reject an ineligible trigger with 409 run_unavailable. Revalidate the
entire pin using the original dispatch's source and PR error rules.
Keep the previous ID as retry_of.
POST A/runs/{id}/cancel takes request_id and returns {ok:true}. Cancel
queued work immediately. Mark running work cancelling until stopped.
Repeated cancellation of a cancelled or cancelling run succeeds.
Use 409 run_unavailable for cancellation of any other terminal state,
cancellation during recovery_required and rerunning a nonterminal job.
Only operator reconciliation can clear recovery_required.

Use `manage.py scan_workflows REPO_ID` for one bounded observation.
Evaluate branch changes, pull changes and UTC schedules on enabled
latest revisions, under the authority granted by the owner when publishing.
Observe the current branch on first scan and whenever its tip changes.
Observe each matching open PR on first scan, reopen or a new pair of
tips. Track absence as well as presence. Key schedule slots by integer
UTC minutes since the epoch divided by interval, rounded down. Admit
the current slot at most once, without a backlog of missed slots.
A missing branch has no runnable input. A full queue leaves the
observation pending. Report counts and pending work without sensitive
data. Rescans and concurrent scanners must converge. Give later PRs
and workflows a turn even if an earlier target is unavailable.

Give each scan a 10-second deadline and a durable cursor. Examine at
most 100 workflow and source pairs per call, in revision ID then PR
number order. Resume incomplete scans and wrap on the following pass.
On a busy repository, exit with a retryable error. Only advance the
cursor past a full-queue target if it remains eligible for a later pass.
A changed trigger or definition starts a new observation history.

## External dispatch

Mirror the [package credential lifecycle](distribution.md) for
/account/dispatch-tokens. GET pages active tokens. A row contains
{id,repo_id,workflow_id,issuance_id}. Session-only POST takes
{repo_id,workflow_id,password,issuance_id}. Require an unrestricted owner,
a current enabled revision with the external trigger and the existing
password checks, throttling and global issuance reservation. Return that
row plus token, shown once. Store only a digest of a random 32-byte
base64url value without padding prefixed with run_. Cap active dispatch
tokens at 1,000 per issuer. POST /account/dispatch-tokens/{id}/revoke
takes {password} and returns {ok:true}. Permit listing and revocation
after the definition changes. Include this family in account recovery.

Only POST A/workflows/{id}/dispatch accepts this bearer family. Use the
same {oid,request_id} and {id} response as a manual dispatch. Enforce an
exact repository and version match before replay. Reject invalid,
revoked and misplaced credentials with 401 invalid_credentials. A valid
dispatch token never enables the manual trigger. Require external on
that revision. Revalidate the issuing owner and token on every use.
A replay may return an already admitted ID after supersession but cannot
admit another job. No CLI or web code may follow a redirect with a token.

Derive the dispatch kind from the authenticated principal. Manual
requests use ordinary account receipts. External requests use a separate
receipt keyed by immutable dispatch token ID and request_id. Keep these
receipts after revocation. Include the kind, route and input fields in
the fingerprint. Within one namespace a mismatch after authorization
gets 409 request_id_conflict. The same UUID on different dispatch tokens
or between manual and external requests denotes separate submissions.
Neither can replay or reserve the other's key. Replaying a manual receipt
with another authorized user credential of the same account cannot
replace the original credential on the job.

Store the authority separately from the displayed trigger. Use one of
automatic (publishing owner), session (user and session digest), ordinary
token (user, ID, digest, repository and scope as in the merge queue) or
dispatch token (issuer, ID, digest, repository and revision). Keep these
pins immutable without preventing credential revocation. Enforce valid
combinations in SQL. Only automatic authority can produce branch or
schedule, only dispatch tokens produce external, and only sessions or
ordinary tokens produce manual. Pull allows automatic, session and
ordinary token authority. A manual PR
run and an automatic PR run both display pull but must revalidate their
own authority. A rerun always captures the requesting writer's authority.

## Running work

Use `manage.py process_automation REPO_ID [--limit N]` with a default of
one run, maximum eight. Claim the oldest waiting job under the repository
lock and an immediate SQL transaction. Keep a separate nonblocking
per-repository execution lock through cleanup. Revalidate the exact
credential, actor, role, current workflow including dependencies, branch
or open PR generation and both tips at claim and finalization. Reuse the
merge queue's session digest lookup and token checks for user requests.
Automatic work depends on the publishing owner's active authority.
Never hold the writer lock across test execution. A later attempt may
enter the queue while an earlier one is running.

Export the branch tip or PR head, without merging. Allow at most
4,096 regular files of 8 MiB each and 32 MiB total per run. Reject
unsafe paths, duplicate paths, .git components, symlinks, submodules
and missing objects. Never evaluate filters or hooks. Supervise Git
with a shared 10-second export deadline. Use a fresh mode 0700 workspace
per claim and leave the bare repository out of the sandbox.

A worker creates an empty staging directory and records its device and
inode before moving it into place with Linux renameat2 and RENAME_NOREPLACE.
After interruption it may remove an empty staging directory for its
own claim. It must verify a published workspace before deleting it.
Failure to establish ownership requires operator recovery.

A trusted launcher runs each command in a fresh transient systemd user
scope under the worker's slice. Generate a random claim and unique scope
identity, commit them before launch and check them before every update.
Use one CPU, 256 MiB RAM, no swap, 32 tasks, OOMPolicy=kill, runtime
of step seconds plus five seconds and TimeoutStopSec=2s. Verify the
scope's actual limits and membership before running untrusted code.
Measure the step timeout independently. Set an overall 180-second
deadline per run including export and cleanup. Limit lock acquisition
to the remaining budget. Reserve 350 ms for the final SQLite commit,
including its 300 ms busy timeout. This bounds lock waits. A kernel or
storage stall can still delay a write already in progress.
Use bubblewrap with
explicit user, PID, IPC, network, UTS and cgroup namespaces, no further
user namespaces, no capabilities, new session and parent-death handling.
Mount trusted /usr read-only with applicable runtime symlinks, private
/proc and /dev, read-only /src as cwd and an empty 8 MiB tmpfs at /tmp.
Each step starts clean. Provide only PATH=/usr/bin, HOME=/tmp and
LANG=C.UTF-8. Use closed stdin and no host descriptors, project settings
or secrets. Refuse execution on missing isolation or resource controls.

### Launch and interruption

Before spawning, persist the run, claim, step index, unique unit name
and a pending launch state. Start a trusted helper in the transient
scope with a private one-way permit pipe. Only the worker holds its
write end. Do not inherit it into a child or pass it to another worker.
Start from a trusted directory outside the workspace. The helper must
neither open the workspace nor run a job until granted permission.
After registration and limit checks it signals readiness and waits at
most five seconds for one exact permit byte. EOF, timeout or malformed
input aborts the launch. Consume and close this channel before sandbox
entry. No job can signal readiness or obtain a second permit.

The worker verifies the registered unit and cgroup, rechecks the claim
and cancellation, then commits the unit's systemd InvocationID and
authorized launch state before sending the byte. All operations have
deadlines within the run budget. Never reissue a permit. If the worker
dies before registration, the pending helper can only observe EOF.
If it dies after authorization, the unit was already registered and
can be identified by its stored name and invocation. Reconciliation
requires exclusive execution lock ownership and proof the old permit
writer is gone. Check the actual unit and tasks before releasing the
workspace. An absent unit is safe only if a late launch cannot run.
Treat ambiguous claims, mismatched identities and failed inspections
as recovery_required. Never stop an unrelated invocation.

A cancellation before authorization skips the command and produces
no log chunk. The launcher acknowledges a successful exec separately
from the command's exit status. It frames output by length and reports
the signed wait result separately. A command killed by a signal has
a null exit code. After the command exits, drain buffered output without
waiting for a descendant to close the pipe. The Linux helper sets and
checks its non-dumpable flag before spawning the command to protect
the control pipe. For a declared artifact and exit zero, the helper
appends a four-byte big-endian length and that many bytes after the
wait result. Zero length means collection failed. Logs have their own
budget. The step deadline covers both streams.

Stop on the first failed step. Merge stdout and stderr into a single
ordered pipe inside the sandbox. Keep launcher and isolation diagnostics
on a separate bounded channel. Retain the first 256 KiB across the run,
including line breaks. A byte beyond the limit stops the run with reason output_limit
and truncated=true. Decode as UTF-8 with replacement. Preserve blank
lines. Record progress after each step. Check cancellation and claim
ownership at least once a second during execution. Stop the whole scope
on cancellation, timeout, loss of claim or output overflow. Verify no
remaining tasks and remove only the verified workspace before recording
a terminal state. Treat uncertain launch, containment or cleanup as
recovery_required. Keep that repository's execution blocked until resolved.

Use `manage.py reconcile_automation REPO_ID` with the execution lock to
recover abandoned running, cancelling and recovery_required jobs. Check
durable identity against the actual scope before stopping it, handle
already absent scopes and finish cleanup. Refuse ambiguous ownership.
Record interrupted jobs as failed with reason interrupted, or cancelled
if cancellation was requested. Never automatically execute them again.
For offline restore, disarm execution, stop old workers, reconcile and
cancel outstanding waiting jobs before resuming. Support a
`--cancel-waiting` switch for that last step. Recovery works with the
runner disabled. Test repeated recovery after abrupt worker exit.

## Results

- GET A/runs accepts optional before, name, trigger, status and ref
  filters. Match exact values and combine filters. Ref is the source
  branch name, including the head branch for PRs. Accept historical names.
- GET A/runs/{id} returns a Run plus steps. A Run contains
  {id,workflow_id,name,version,trigger,actor,ref,oid,number,generation,
  base_oid,retry_of,status,reason,created_at,started_at,finished_at}.
  Oid is always the tested commit. Number, generation and base_oid are
  null for branch jobs. Use the publisher as actor for automatic jobs.
  Retry_of and timestamps for events that have not happened are null.
  Triggers are manual, external, branch, schedule and pull. Manual PR
  jobs use pull. Reruns use pull for PRs and manual for branches.
- Use waiting, running, cancelling and recovery_required for nonterminal
  states. Terminal states are success, failed, cancelled, stale and
  blocked. Report stale for moved or missing source or changed PR state.
  Report blocked for lost authority or disabled or superseded workflows.
  Discard output on these failed rechecks. Cancellation takes precedence
  over successful completion. Use null reason for normal progress and
  success. Otherwise use a short stable value from cancelled, interrupted,
  exit, timeout, output_limit, isolation, export, source_changed,
  permission_changed, workflow_changed, artifact_invalid, artifact_quota,
  artifact_audience or recovery_required. Never send
  raw launcher diagnostics, environment or file paths to clients.
- Steps in definition order have {name,status,duration_ms,exit_code}.
  Use waiting, running, success, failed, cancelled or skipped. Duration
  and exit code are nullable integers. Never manufacture an exit code.
- GET A/runs/{id}/log returns {chunks,truncated,expired}. A chunk has
  {step,text}. Return at most one per started step in definition order.
  Keep captured bytes in the worker until cleanup and final checks
  succeed. Publish output in the same transaction as the terminal
  result. Step progress can be visible earlier. For nonterminal states,
  stale or blocked jobs and interrupted attempts without authorized
  output, return {chunks:[],truncated:false,expired:false} until expiry.
  Never persist output on a failed authorization or source recheck.
  Permission checks apply to every read, including expired logs.
  Keep logs for 30 days after completion. Thereafter return empty chunks
  and expired=true. Purge expired bytes in bounded batches during worker
  maintenance. Search locally within returned text. Use literal,
  case-sensitive matching and one-based step-relative line numbers.
  Show the matching step, surrounding lines and links to the selected
  line. Render controls visibly in web and terminal output. JSON keeps
  original data. Escape terminal sequences even when no search is active.

## Private workflow artifacts

An owner can save one file from a command. For example, use this step
in a repository that has a README.md at its root.

```json
{
  "name": "bundle",
  "argv": ["/usr/bin/cp", "README.md", "/tmp/guide.md"],
  "seconds": 5,
  "artifact": {"filename": "guide.md"}
}
```

Each step has a fresh 8 MiB temporary filesystem. Write the file directly
under `/tmp` in the step that declares it. Use 1–120 ASCII letters, digits,
dots, underscores or hyphens. Start with a letter or digit and avoid a
trailing dot. Names must be unique after expanding reusable workflows.
The helper accepts only nonempty regular files with one link and a size
of at most 8 MiB. Missing or invalid output fails the run with
`artifact_invalid`. The combined limit is 16 MiB per run. Exceeding it
or the [repository quota](../TECHNICAL.md#private-artifact-storage)
fails the run with `artifact_quota`.

Only successful runs retain artifacts. The worker publishes them together
after sandbox cleanup and the final source and access checks. A failed
later step discards earlier outputs. A rerun gets its own files.

Repository members can download the default output even if the project
is public. Visitors cannot. To limit access to a [Hybrid space](hybrid-guide.md),
copy the declaration from **Spaces → Files → Private workflow artifacts**.
It adds the space's 32-character ID and integer audience version.

```json
{"artifact":{"filename":"guide.md","space":"0123456789abcdef0123456789abcdef","version":3}}
```

The owner must review the current audience before publishing a workflow.
If the version changes or the space closes before the run finishes,
publication fails with `artifact_audience`. Review the new audience and
publish an updated workflow. Existing files follow current space access.
Invitees can read all unexpired outputs. The invitation preview includes
the count and requires a new review when that set changes.

Only the unrestricted owner sees the space ID and version in workflow
responses. Other members see the filename and `"restricted":true`.
Commands, logs and filenames remain visible to repository members.
Keep sensitive information out of them. Space output uses the same
ordinary Git export as other jobs. The job has no access to private
space sources or credentials.

### Read and publish outputs

- `GET A/runs/{id}/artifacts` returns `{items}` for files the member
  can read. A scoped repository token cannot read space output.
- `GET R/spaces/{name}/artifacts` returns a page for current space
  readers using an unrestricted account, including viewers without
  project membership. Use the space ID for `{name}`.
- Append `/{file_id}` to either collection for metadata or
  `/{file_id}/content` for a download. Metadata includes id, filename,
  size, sha256, workflow author, created_at, expires_at, removed_at, step,
  audience (`members` or `space`) and media (`other`). After expiry,
  removed_at equals expires_at and content returns 410 `artifact_expired`.
  The server verifies size and SHA-256 and rechecks access after reading.
  The web and CLI clients verify the bytes before offering or saving them.
- A writer can choose **Add to release** on a member artifact and
  confirm the audience. `POST A/runs/{id}/artifacts/{file_id}/promote`
  takes release_id, sha256, visibility and request_id. The release must
  point to the tested commit or the server returns 409 `source_mismatch`.
  The result is `{id}` for an independent release asset. Publication
  uses the usual release permissions, quotas and retry rules. Expiry
  leaves the release copy and prior downloads intact. Space output
  cannot be promoted.

## Protected branch requirements

GET A/requirements?branch=NAME is owner-only. Return {branch,version,
workflows} with the existing merge-policy version and a sorted list of
required workflow names. Validate branch syntax without requiring an
existing ref. An unprotected branch returns an empty list and the saved
version, or zero if no rule exists. POST A/requirements takes {branch,version,
workflows,request_id} with comma-separated names or the empty string.
Accept up to 16 distinct enabled pull workflows targeting that protected
branch. Reject a nonempty list on an unprotected branch, duplicates,
unknown, disabled or blocked workflows, missing pull triggers and wrong
targets with 400 invalid_input. Match versions before editing. Return
{ok:true} for a valid unchanged set without a version bump or audit
entry. For changes return {ok:true}. Bump the shared policy version and
audit actual changes. Use 409 policy_changed for stale edits. Keep
requirements when editing manual checks. Reject removing protection
with outstanding requirements with 409 requirements_present. Explicitly
clear requirements first. Disabling or changing a required workflow
leaves an unsatisfied requirement until repaired or removed.

GET P/runner-checks returns {generation,revision,items} with the review
summary's current generation and revision or null revision. A row is
{name,workflow_id,enabled,run_id,status}. Sort required names, include
the latest workflow ID, and set enabled=false for an incompatible
definition. Use null run_id and status when no applicable run exists.
Recheck authority and visibility as for GET P/review. Require success
of the highest admitted pull run ID per required name on the current
enabled revision, PR generation, base and head. Apply the same predicate
in summary, immediate admission, queue dispatch and final publication.
Emit checks_required once across both kinds. Maintain manual result
history independently. Keep private data out of guest responses.

## Clients

Expose the [Runs and Settings workflows](automation.md#reading-and-operating-a-run)
under /repos/{id}/runs, /runs/{runId} relative to the repository and
/settings?tab=automation. Keep /account dispatch pagination independent
with dispatchBefore. Show the exact expanded commands, target, triggers
and time budget before publishing. Label a scan as an observation which
can miss intermediate changes. Confirm dispatch with the selected commit,
confirm rerun or cancellation with the attempt number. Keep request IDs
and submissions through uncertain errors. Clear private data on confirmed
access loss. Suppress writes while checking permissions. Include
runner checks and a link to each applicable run alongside manual checks
on the PR for members. If an automation route is missing, keep other
workflows available. Use the [examples](fixtures/runs.json)
for request and response shapes.

### Web navigation and recovery

- Settings opens General by default. Link to Automation with
  `?tab=automation`. Guard edits, pending writes and uncertain retries
  across tab changes, including browser history. Refresh the shared policy
  version on return. On requirements_present, link directly to Automation
  so the owner can clear requirements before removing branch protection.
- Use `/account?tokens=dispatch` with dispatchBefore. Explicit family
  selection wins. If absent prefer dispatchBefore, then packageBefore,
  then repository tokens. Preserve the independent cursors, fork retries,
  one-time values and uncertain issuance IDs across history navigation.
  Offer only can_administer repositories and enabled latest workflows
  with external. Mask credential errors. Label tokens with repository ID,
  workflow revision ID and issuance UUID in both clients. No per-row lookup.
- Accept the Runs list and positive-ID detail routes as safe sign-in
  returns. Keep literal search and context out of URLs. Link log lines
  with `#step-<name>-L<line>` and focus the selected line. Keep keyboard
  focus and reading position on refresh. Avoid nested vertical scroll
  areas at 320px. Treat an unpublished log as pending while running.
- Clear member-only data immediately on authentication failure or
  confirmed denial, including on public repositories. Do not retain
  prior automation results while refreshing a denied membership.
  When checks_required appears, the PR header and blocker message
  must cover runner-only failures too. Visitors get a generic checks
  message. Show members specific runner details only when the summary
  and runner results agree on revision and generation.

### CLI

Use these gp commands with the existing --json and error conventions.
R is a repository ID. W is a workflow revision ID. N is a run ID.
All writes support --request-id. Print the UUID before submission.
Use --before on paged lists. No anonymous access. The dispatch credential
can only be used with workflow dispatch. Never suggest a repository read
with that credential.

```text
workflow list R
workflow show R W
workflow history R W
workflow validate R NAME --version V --file FILE
workflow publish R NAME --version V --file FILE [--sha256 DIGEST]
workflow disable R W
workflow dispatch R W --oid OID
workflow requirements R --branch BRANCH
workflow require R --branch BRANCH --version V --workflows CSV
run list R [--name NAME] [--trigger TRIGGER] [--status STATUS] [--ref REF]
run show R N
run artifacts R N
run download R N FILE_ID --output PATH
run logs R N [--step NAME] [--find TEXT] [--context LINES]
run rerun R N
run cancel R N
pr run R NUMBER W --generation G --base-oid OID --head-oid OID
pr runner-checks R NUMBER
auth dispatch-tokens
```

Read the definition file once, bounded to 16 KiB. Publish the exact UTF-8
string, including whitespace. Print its SHA-256 to stderr with the UUID
before transmission. On explicit --request-id require --sha256 and reject
changed bytes locally with exit 2, as for package publication. Retry
dispatch with the original credential. The log command prints the complete JSON
response with --json, rejecting output filters in that mode. In human
mode accept a nonempty search up to 200 characters and 0–10 context
lines, default two. Report no matches separately from expired output.
List tokens without showing secrets. Credential creation and revocation
use the browser session only.
