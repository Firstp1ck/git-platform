# Review and merge

A reviewer approves the two commits shown in a pull request. A writer
then lands that exact change or sees why it could not land. The recorded
result must identify the actual commit, tree and parents. After a response
is lost or the host restarts, an operator can determine what Git published
without running the merge again.

This design follows [developer account 1](github-research/developer-perspectives.md)
on incorrect grouped squashes. Process one pull request at a time. Even
two queued changes to different files require separate comparisons against
the target tip each would change.

## Lifecycle and permissions

Use the [existing credentials and roles](identity.md). R is /repos/{id}
and P is R/pulls/{number} under /api/v1. A readable repository gives
access to review summaries, decision and check history and merge results.
Never return session identifiers, token metadata, filesystem paths or raw
Git diagnostics in these responses.

- Writers with can_push may close, reopen, merge, queue or cancel. A writer
  other than the PR author may approve, request changes or withdraw their
  own decision. A read token never votes. Existing discussion and replies
  retain their own permissions. A vote never changes a discussion thread.
- Only can_administer can set branch policy or attest a manual check. Label
  those checks as manual. Reserve a separate producer for automated runs.
  Calling the manual endpoint can never report a runner's result.
- A PR starts open at generation 1. Closing cancels any waiting attempt.
  Reopening increments the generation. Merged is terminal. Preserve the
  description, history and comments after a branch disappears. Files and
  patches compare current refs. A [fork submission](community.md#proposing-a-change)
  uses its published ref. An explicit update advances the generation and
  invalidates waiting attempts, even if a later update restores an old tip.
  Show historical landing evidence separately.
- Bind each decision, check and attempt to PR, generation, base_oid and
  head_oid. Use full lowercase SHA-1 commit IDs. Only the latest decision
  by each active, currently eligible reviewer for that tuple counts.
  Withdrawing cancels that reviewer's vote. Changing a grant can remove
  an approval or objection. Revoking the credential used for a completed
  decision leaves the historical act intact. Never count a vote from a
  previous generation. Recheck the current pair before publishing.
- An outstanding request for changes blocks even an unprotected PR merge.
  Require the policy's minimum number of independent approvals and success
  on every required check for the same pair. A missing, pending, failed
  or cancelled required check blocks. Optional checks are informative.
  The most recent report for a manual context supersedes older ones.
  Future automated producers must also compare attempt identity before
  reporting, so a late completion cannot supersede a newer run.

### Branch rules

By default no branch is protected. Owners can opt in for an existing,
exact branch name. Only the service can change or delete a protected ref.
While protected, even an owner must use a PR to advance it. Keep fetch
available. An owner can remove protection explicitly. Audit every policy
change. Keep names, check lists and counts bounded. Compare expected
policy version on edits so an old settings page cannot overwrite a new
rule. Retain a monotonic version after removing protection.

Serialize receive-pack RPC and merge publication with one bounded lock
per immutable repository ID, including aliases. Authenticate and authorize
both discovery and RPC. Read the bounded request body before locking.
Acquire the repository lock before any write transaction. Revalidate
the principal, access and current policy after acquiring the lock.

Advertise protected branches on receive discovery. The sender needs
their tips to exclude shared history from the pack. On the receive-pack
POST only, set server-controlled receive.hideRefs for HEAD and every
present protected refs/heads/NAME. Git enforces the rule even if policy changed
since discovery. Keep HEAD available for clone. Apply transfer.hideRefs
for refs/git-platform including the prefix itself on discovery and RPC
for both services. Only upload-pack exposes the
[published proposal refs](community.md#snapshot-admission-and-recovery)
under refs/git-platform/proposals. Reserve refs/git-platform/merges/{id}/result and
refs/git-platform/merges/{id}/source. Disable repository hooks and
replacement objects. When a protected branch is missing, hideRefs would
also hide unrelated descendants. For that POST only, use the application’s
own executable receive_hooks/update to reject the exact missing names.
Refuse the push if the application check is unavailable. The hook path
comes from the installed application, never from repository data.
Verify actual refs following
a rejected mixed push. Git can accept other refs in a non-atomic push.
Keep the lock effective while a Git writer can still run if its parent
is terminated. Do not hold a SQLite transaction while waiting for Git.

Pass the locked file descriptor to the actual Git writer and its children
using pass_fds. Closing the host’s copy must leave the lock held while
a child can still commit refs. Close descriptors on exit without an
explicit unlock. Use a stable private lock file per repository and a
three-second acquisition deadline. Never unlink and recreate a live lock.
Share one ten-second Git deadline across the work for a single review
operation, including reconciliation and verification. Keep the existing
60-second RPC limit for Git transport. Return 503 service_unavailable
on lock timeout. This includes votes, manual reports and policy edits
during a long push. Never spend a fresh budget on each child process.

## Landing one change

Use one publication service for immediate and queued attempts. Serialize
decisions, manual reports, lifecycle changes, policy, cancellation and Git
writers against the same repository lock. A waiting job releases the lock
until dispatch. Each accepted command saves an immutable {id} receipt and
its attempt in the same transaction. Follow the collaboration receipt
namespace, including pending fork exclusions. Check current capability
before replay and replay before checking current tips, lifecycle or policy.
An acknowledgement identifies the attempt. Only verified evidence permits
the clients to report a merge.

1. Accept only a current open PR with fresh tips, required reviews and
   checks. Reject empty changes and missing or unrelated branches. Allow
   at most one active attempt per PR. Serve the oldest waiting ID first
   per repository and target. An immediate command cannot jump the queue
   or bypass queue-only policy. Closing or cancelling cannot undo a merge.
2. Retain the authorizing token's ID and scope identity or a one-way
   digest of the browser session key. Never store a raw credential in
   the queue. Resolve the same active principal at dispatch and before
   admitting publication. Expiry, logout, recovery, revocation, a changed
   scope or insufficient permissions stop the attempt. A new token for
   the same user cannot take its place.
   For a browser session, add a nullable, uniquely indexed
   merge_session_digest column to django_session with a migration
   dependency on sessions. Set it on the existing session row in the
   transaction that accepts the attempt. The queue stores only the SHA-256
   digest. At dispatch and final authorization, resolve the index, recompute
   the digest and authenticate afresh with SessionStore and get_user.
   Require the same active user. An unexpired session row alone proves nothing after a
   password reset. For a token match its ID, digest, actor, scope and
   repository against a live row without a foreign key that blocks
   revocation. Recompute reviewer eligibility using the current union of
   direct and team grants independently of the original voting token.
3. Under the repository lock, capture fresh tips and compare with the
   queued pair. A stale attempt ends without writing refs. Require a new
   comparison and explicit submission. Never silently rebase. Recheck
   the current policy, reviewer eligibility and check results.
4. Compute a candidate with bounded git merge-tree --write-tree on those
   exact OIDs. Exit 1 means conflict even if stdout contains a tree.
   Reject empty results, unrelated histories and ambiguous merge bases.
   Build with git commit-tree, a controlled identity and an attempt ID.
   For merge use parents [base,head] in order. For squash use [base].
   Require the exact computed tree and parents in the raw commit headers.
   Independently check changed paths and modes where only one branch
   changed a path. Track renames across the comparison so an edit
   to an old path can land at the new name. Fail closed on unexplained omissions or additions.
5. In a short immediate SQL transaction, revalidate credential, rights,
   lifecycle, policy and review requirements. Record the exact candidate,
   tree, inputs, fully qualified source and target refs and method as a
   durable publication intent. Committing that intent admits the Git
   operation. It can finish after revocation, as an admitted push can.
   No later job inherits that authorization.
6. In one git update-ref --stdin -z transaction verify the head, compare and
   advance the target from the expected base, and create permanent internal
   result and source refs for this attempt. The source ref retains the
   original change even after a squash and branch deletion. Read back the
   target, both evidence refs and raw commit. Require the exact tree and
   ordered parents. Then record the merged state, result and audit event
   once in SQL. Never infer success from the attempted write or the PR row.
7. Verify historical evidence on read. Distinguish a verified merge from
   whether the result is still reachable from today's branch. A descendant
   can revert content. An unreadable ref or missing object must be visible
   to the caller.

## Restart and upgrade

An accepted direct attempt starts as waiting with queued false. While
holding the lock, prepare it inline. If the host stops before recording
a publication intent, the next holder marks the abandoned direct attempt
failed. An operator can do this with reconcile_merges. Keep the receipt
and require a new submission. A queued attempt interrupted before intent
remains waiting for the next queue run. Only that command may dispatch it.

Reconcile every unresolved intent under the same lock before admitting
another writer. First check HEAD.lock, packed-refs.lock and the lock
files for the source, target and both evidence refs. An abandoned lock
requires operator recovery, even when all four refs look unchanged.
Report recovery_required and the attempt and repository IDs without paths.
Only the operator may remove abandoned locks after stopping writers,
checking Git processes and inspecting the refs against the offline backup.
Never remove a Git lock based on a dead parent PID.
If target and evidence match the verified candidate,
finish SQL exactly once even if the original credential has expired.
Treat an intent as failed only when Git confirms the base is unchanged,
both evidence refs are absent and no prepared ref transaction remains.
Require a fresh authorized submission. A read error cannot prove absence.
If verification runs out of time after admission, keep the intent
publishing. The next lock holder can verify it with a fresh deadline.
Refuse new writes with service_unavailable until verification succeeds.
A split update, unexpected target, corrupt object or mismatched evidence
requires operator recovery. Block writes that could obscure what landed.
Never force the ref back or hide uncertainty as an ordinary conflict.

Provide bounded management commands to drain queued work and reconcile
interrupted merges. Report per-repository outcomes and exit nonzero when
operator action is needed. No background service starts implicitly.

Stop old writers and back up the complete installation before migration.
Start 0007 with a read-only check of every existing bare repository,
including unpublished copies. Look for refs/git-platform itself and any
descendant in loose and packed refs. Abort before schema changes on any
collision or unreadable repository. Report the affected repository IDs.
Do not rename, adopt or delete a ref. A reservation without Git storage
is permissible only if the repository is not ready.

Add separate tables for lifecycle, decisions, checks, policy and attempts.
Keep the existing relationship and discovery triggers. Backfill one
open generation-one lifecycle per PR. An AFTER INSERT trigger on
hosting_pull creates that row for every new PR. Enforce one row per PR
and prevent deletion, replacement and reassignment. Protect Pull.base,
Pull.head and Pull.number against update or replacement in SQL even
when two names refer to the same commit. Bind each attempt to those
names from acceptance through historical verification.

Enforce enums, foreign keys, attempt consistency and uniqueness of active
and merged attempts in SQL. An active attempt must identify exactly one
original credential. Reference tokens by plain metadata columns only.
Revocation cannot delete history or be blocked by it.

Refuse reversal before any destructive step if any decision, check or
attempt exists, any policy version is positive, or any PR differs from
open generation one. Allow reversal of a clean migration with only the
initial lifecycle rows. Remove the session index and added column on
reversal. Roll back from an offline backup and verify actual Git refs
before reopening the host.

## HTTP contract

See the [response examples](fixtures/landing.json). Each is a separate
snapshot. The merge and squash examples show alternative outcomes.
The missing_source example is a public reader viewing a historical
merge after source deletion. Use the original revision and pull request
from [the review fixtures](fixtures/responses.json) as inputs.

Keep existing PR creation inputs, discussion, Files, Activity and Notice
shapes. Add state (open, closed or merged) to each Pull on GET R/pulls
and GET P. POST R/pulls returns the creation snapshot with state open
even on replay after a later close or merge. Refresh before displaying
current state. Use the separate summary for all merge actions.
To display PR state on boards, clients request
GET R/projects/{id}?lifecycle=1 and GET R/project-targets?kind=K&lifecycle=1
for K equal to issue or pull. Accept only the literal 1 when supplied.
Return 400 invalid_input for other values, repeated or unknown fields.
With this flag report the actual PR state. Without it the response labels
every PR open, even if closed or merged. Issue state stays independent
of PR state and column.

Retry either GET once without lifecycle only on 400 invalid_input.
Preserve other errors. Accept a Pull without state. Treat missing
lifecycle as unknown, preserve the original
JSON in CLI output and withhold merge controls until a valid summary
arrives. Never retry a write against a different contract.

For a summary or individual attempt, authorize before lock acquisition.
Under the repository lock capture the visibility version, read Git
outside SQL, then recheck the current credential and repository access
and assemble the SQL portion in one short transaction. Apply denials
before returning 503 service_unavailable for a changed visibility version.
Discard the earlier snapshot even when the repository is public again.
Serialize against policy edits and publication so the summary cannot
mix states. Use a single authorized transaction for SQL-only reads.

Use the existing decimal ID, UTC timestamp, JSON error and 50-row paging
rules. A new POST takes exactly the named fields plus request_id. Send
all values as strings. Return 200 {ok:true} except for accepted merge and
queue attempts which return 200 {id}. All new GETs except the policy editor
allow anonymous public reads. The existing project target picker still
requires write access. Check current repository access first.
Read-only tokens can read summaries. Owners need an unrestricted
account to edit rules or post check results.

### Policy editor

Require can_administer for both reads and writes. GET R/merge-policy
without parameters returns {items:Policy[]} with all protected rules in
branch name order, including rules whose branches disappeared. Limit to
32 entries. GET R/merge-policy?branch=NAME returns one Policy, including
a default or disabled rule even if the ref is missing. Validate the full
refs/heads/NAME with git check-ref-format. Reject invalid names, excess
length, duplicate checks or empty entries with 400 invalid_input.

POST R/merge-policy returns 200 {ok:true} on success. Refresh the rule after
success because a replay may describe an earlier edit. The request takes
branch, version, protected, approvals, checks and queue_only. Use "true"
or "false" for booleans. Version is the current nonnegative integer as a
decimal string. An untouched branch starts at 0. A real edit increments
it by one. Use 409 policy_changed on mismatch. Disabling requires zero
approvals, no checks and queue_only false. Permit disabling even after a
branch disappears. Preserve at most 32 simultaneous protected branches.
Max branch length for protection is 255 UTF-8 bytes. Reject absent
branches on enable with 404 ref_not_found. Accept 0–10 approvals and up
to 16 unique check names as a comma-separated string without spaces,
empty for none. A check name matches [a-z0-9][a-z0-9_-]{0,31}.
A Policy is {branch,version,protected,approvals,checks,queue_only},
using real booleans, integers and a sorted list of names. This version
requires manual contexts only. Audit the branch and version within the
200-character audit bound, using a digest for overlong subjects.

### Review resources

- GET P/review returns {state,generation,revision,policy,decisions,checks,
  blockers,attempt,can_decide,can_report,can_manage}. Use the existing
  {base_oid,head_oid,merge_base_oid} or null when comparison is unavailable.
  Policy describes the target. Decisions and checks are the latest effective
  entries at this generation and pair, ordered by actor and check name
  respectively. Omit body from summary decisions so the complete response
  fits the CLI read limit. Omit withdrawn and ineligible decisions.
  Use empty lists when revision is null. Attempt is the latest Attempt or null. The three
  flags describe actor permissions (independent writer, administrator,
  writer) before lifecycle and blockers. Never infer them from the role.
- GET P/reviews and GET P/checks return {items,next} histories with optional
  exclusive before ID, newest first. Include superseded, withdrawn and
  stale records. Each Decision is {id,actor,generation,base_oid,head_oid,
  created_at,decision,body}. Each Check is {id,actor,generation,base_oid,
  head_oid,created_at,producer,name,status}. Producer is manual. Check
  contexts and votes stay distinct. Return at most 1,000 current decisions
  and 100 current check names. Enforce the cap on adding a distinct name
  or voter for the pair. Never truncate a blocker.
- POST P/decisions takes generation, base_oid, head_oid, decision and body.
  Decision is approve, request_changes or withdraw. Body is at most
  4,000 code points, nonblank for request_changes and optionally empty
  for approve or withdraw. POST P/checks takes
  generation, base_oid, head_oid, name and status (pending, success,
  failure or cancelled). Require an open PR and current pair on both.
- POST P/state takes generation and state (closed or open). Require the
  other nonterminal state. A missing branch does not prevent closing.
- POST P/merge and POST P/queue each take generation, base_oid, head_oid
  and method (merge or squash). GET R/merges/{id} returns Attempt.
  GET R/merges returns a page of attempts newest first with optional before.
  POST R/merges/{id}/cancel takes only request_id. Any current writer can
  cancel a waiting attempt. Return 409 attempt_finished if no longer waiting.

Blockers is an ordered subset of recovery_required, merged, closed,
comparison_unavailable, empty_change, active_attempt, changes_requested,
approvals_missing, checks_required, queue_only, queue_waiting. The last
two prevent only immediate submission. For a closed or merged PR return only
merged or closed, except when repository recovery is required. Mark
missing comparisons with comparison_unavailable on open requests.
Compare the merge-base and head tree IDs for empty_change. Do not list
changed files for this check. The 500-file preview cap must not disable
the summary or close action. Queue_waiting means another PR has an older
waiting job for the target. A conflict can first become known during
preparation. An invalid generation or state transition gets
409 state_changed. A missing comparison or changed tips on a pinned write
use 409 comparison_unavailable or revision_changed respectively. Other
unsatisfied merge prerequisites at submission return 409 merge_blocked.
Refresh the summary on conflicts. Use 503 recovery_required for unresolved
publication and 503 service_unavailable for transient lock or Git errors.
Do not return an empty list on an operational failure.

When recovery remains unresolved, reject new policy, decision, check,
lifecycle, merge, queue and cancellation writes with 503 recovery_required.
Block queue dispatch and receive-pack writes too. Leave reads, grants,
credential revocation and discussions available. An authorized replay
of an accepted operation still returns its saved receipt before any
recovery denial. No replay may publish a ref again. A structured
503 recovery_required is a definite refusal of a new submission. Both
clients direct the user to the operator and clear the pending retry. Keep an already known attempt ID visible.
Treat 503 service_unavailable, lost responses and malformed server
errors as uncertain on writes. Retry only with the same UUID and fields.

### Attempts

Attempt is {id,number,actor,generation,base_oid,head_oid,method,queued,
status,reason,created_at,result}. Number is the PR number. Queued is a
boolean indicating how the request was submitted. Status is waiting,
publishing, merged, cancelled, stale, blocked, conflict, failed or
recovery_required. Waiting, publishing and recovery_required are active.
Before intent, use stale for changed or missing tips and blocked for a
lost credential, permission, review, required check or policy condition.
Use conflict for merge-tree exit 1. An empty result, ambiguous merge base
or operational Git failure before intent is failed. After intent apply
the reconciliation rules above.
A reason is a display string of 1–200 code points or null. No private diagnostics.
Result is null unless merged. For a merged attempt use {oid,tree,parents,
verified,reachable}. The first three are the historical proof. Verified
reports whether evidence refs and commit headers still match it.
Reachable means the candidate is an ancestor of the current target or
equal to it. Use null for reachability if verification fails or the
target is missing. Omit result from every attempt list row
to avoid 50 synchronous Git checks.
Use the individual resource to verify a merge.

A direct write runs one attempt inline. After durable acceptance return
the receipt even for a later conflict or failed attempt. A failed status
lookup after receiving an ID cannot imply that the command failed. Read
the same attempt again. After a lost acknowledgement, retry the identical
request with the same UUID. Never enqueue a duplicate or accept stale
decisions by moving them onto a new pair.

## Terminal and operator commands

Use the existing global flags. R and N below are the numeric repository
ID and pull number. PIN means the three required options --generation G,
--base-oid BASE and --head-oid HEAD. Never substitute freshly fetched
tips. All writes support --request-id and emit the ID before transmission.
All reads except policy list and policy show allow --anonymous. Keep --json faithful to
the server. A human-readable merge receipt must name the attempt and the
command to verify it. Use a separate status query even after a direct
merge. Never display a receipt as success at landing.

- pr review R N
- pr reviews R N [--before ID]
- pr checks R N [--before ID]
- pr decide R N approve|request_changes|withdraw PIN [--body TEXT]
- pr check R N NAME pending|success|failure|cancelled PIN
- pr close R N --generation G
- pr reopen R N --generation G
- pr merge R N PIN --method merge|squash [--queue]
- merge list R [--before ID]
- merge show R ID
- merge cancel R ID
- policy list R
- policy show R --branch NAME
- policy set R --branch NAME --version V --approvals COUNT
  [--checks COMMA_LIST] [--queue-only]
- policy remove R --branch NAME --version V

Update project show R ID to send lifecycle=1 with the same fallback
as the website. Accept closed and merged PR cards.

Policy set enables protection. Omitted checks mean none. Omitted
--queue-only means direct publication is allowed. Policy remove sends
false, zero, empty and false for the four rule fields in wire order.

Run process_merge_queue REPO_ID [--limit COUNT] and reconcile_merges
REPO_ID as Django management commands. Process up to ten entries by
default and at most 50, one at a time, always the oldest waiting entry
of a target. An entry waiting for queue checks (see the Actions wiki)
keeps its place and the invocation moves on to other targets; later
entries of its target wait behind it. A nonempty queue needs an
operator invocation. Reconcile interrupted
immediate attempts on the same path. Report counts and IDs without
credentials. Recovery must work without a running web process. Distinguish
a busy repository lock from recovery_required in operator output.

## Integration checks

Exercise a protected main through its current name and two aliases.
With only main on the server and history above the push cap, verify a
small first topic push succeeds. Reject direct updates and deletion of
main while keeping a fresh clone and fetch usable.

Measure the first topic push on a separate history of 100,000 small
commits and 300,000 packed objects with only protected main. Record
request size, receive duration and time holding the writer lock. Require
the push to finish within the 60-second RPC budget and the lock to be
held for less than three seconds on the reference host. Compare with
unprotected main. Larger histories remain allowed.

Show a required check blocking the author's merge until another writer
approves and the owner reports success. Change one tip after approval
and show why publication is blocked. Queue two squashes at the same
base. Advance the first, require fresh review of the second and verify
both files in a new clone. Compare against an independent local Git
merge, including an executable bit, a deletion and clean edits to
different lines. Check conflicts and exact parent order for both methods.

Interrupt before refs, after refs and before SQL completion. Test partial
evidence, lost HTTP responses, duplicate submissions, revocation before
admission, cancellation, competing pushes and missing branches.
Kill the disposable host during a push and the Git writer after prepare.
Try a competing writer on restart. Verify session expiry, logout, rotation,
recovery with an old session row, token replacement and removal of one
of two writer grants. Race a summary and verification against a private
interval. Test both directions of client compatibility. Verify
migrated data and SQL guards after migration and offline restore. Check lifecycle
counts after backfill and direct inserts. Include an old PR with a deleted
branch and a collision in a populated backup from migration 0006. Cover author,
reviewer, guest, reader, scoped writer and revoked access in both clients.

## Website

Keep Changed files as the default view. Add Review and merge as a
sibling of Discussion at ?tab=merge. Retain path and support ordinary
links, login return, Back and Forward. Preserve the selected file,
reading position and unsent drafts across tabs. Use the existing leave
warning for review text too. Show a short status by the revision row,
for example “Open · 1 of 2 approvals · tests failed”. Keep the summary
independent of the file list. If it fails, leave the code and discussion
usable and offer Refresh. Never infer readiness from an empty response.

In Review and merge, put blockers and their next steps first. Name the
reviewers requesting changes. Show required checks, including missing
ones, and separate optional reports. Identify the manual producer, actor
and time. Let independent writers vote and withdraw. Let administrators
select a required context or enter a name and report a manual result.
Allow close, reopen and waiting cancellation even with missing branches.
Explain that closing cancels waiting work and reopening requires new
reviews. Fetch earlier reports and decisions only on demand. Label those
from a different pair or generation as historical. On lists and boards
display the recorded lifecycle separately from verified evidence.

Before a vote, report or merge, require the generation and both tips to
match the displayed review. Invalidate confirmations when they change.
Keep drafts, offer Refresh comparison and require a new submission.
Discard stale reads. Suspend controls during access checks, clear affected
drafts and retry state after confirmed permission loss and remove all
private views on repository denial or sign-out. Pass the last confirmed
repository into Review. While checking permissions, suspend actions
without changing useWrite permissions or clearing uncertain UUIDs.
Check each confirmed can_decide, can_report and can_manage separately.
A writer downgraded to reader may still comment. Clear only the lost
actions and their drafts, even when can_collaborate remains true.

Explain merge versus squash using the parent list. Confirm source, target,
both commit IDs, method and immediate or queued operation. Explain that
a queued attempt requires the original authorization at dispatch and an
operator to run the queue. Show the attempt ID and status with Refresh.
After an uncertain response offer explicit retry with the original UUID
and payload. Inside ?tab=merge, offer an on-demand repository-wide attempt list
with older pages and an attempt ID lookup. Include the PR number and
link in each row so users can recover after reloading. Never start
another merge while publication is uncertain. For operator recovery show
the ID and preserve the evidence.

Extend the two revision tracks with the method, generation, result commit,
tree and ordered parents. Keep the source visible as a reviewed input for
squash. Provide selectable full IDs and CopyValue. Separate verification
at landing from today's reachability. Show missing or unreadable evidence
explicitly. No automatic polling.

In Settings show protected rules alongside live branches. Let the owner
enter a branch name directly if enumeration fails. Keep missing protected
branches selectable for removal. Load the current rule on selection. Explain
restrictions on direct pushes and deletion. Confirm removal by name.
On version conflict, show the latest policy alongside the retained draft
and require a new save. Refresh audit history after success.

Use the current typography and colors. Keep actions in a narrow column
beside the reading area on desktop. Stack in reading order below 760px.
Let the navigation wrap without obscuring content. Test at 320 and 375px,
keyboard focus return, announced errors, reduced motion and long names.
Use one confirmation at a time with a visible Cancel button.
