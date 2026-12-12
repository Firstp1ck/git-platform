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
  patches retain their original semantics of comparing current refs.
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
per immutable repository ID, including aliases. Take the lock before any
write transaction. Resolve the principal and refresh current rights and
policy after acquiring it. Apply server-controlled receive.hideRefs for
each protected ref on receive discovery and RPC. Apply transfer.hideRefs
for the private merge evidence namespace on both Git services. Leave
hooks disabled and replacement objects off. Verify actual refs following
a rejected mixed push. Git can accept other refs in a non-atomic push.
Keep the lock effective while a Git writer can still run if its parent
is terminated. Do not hold a SQLite transaction while waiting for Git.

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
   changed a path. Fail closed on unexplained omissions or additions.
5. In a short immediate SQL transaction, revalidate credential, rights,
   lifecycle, policy and review requirements. Record the exact candidate,
   tree, inputs and method as a durable publication intent. This commit
   admits the following Git operation, just as an already admitted push
   can finish after revocation. No later job inherits that authorization.
6. In one git update-ref --stdin transaction verify the head, compare and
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

Reconcile every unresolved intent under the same lock before admitting
another writer. If target and evidence match the verified candidate,
finish SQL exactly once even if the original credential has expired.
If the original base remains and both evidence refs are absent, require
fresh authorization and validation before any retry. A split update,
unexpected target, corrupt object or mismatched evidence requires operator
recovery. Block further repository writes that could obscure what landed.
Never force the ref back or hide uncertainty as an ordinary conflict.

Provide bounded management commands to drain queued work and reconcile
interrupted merges. Report per-repository outcomes and exit nonzero when
operator action is needed. No background service starts implicitly.

Stop old writers and back up the complete installation before migration.
Add separate tables after 0006 for lifecycle, decisions, checks, policy
and attempts. Preserve the existing relationship and discovery triggers.
Give old PRs the same initial state as new ones. Enforce enums, foreign
keys, attempt consistency and uniqueness of active and merged attempts
in the database. Check for pre-existing evidence namespace collisions
before reserving it. Refuse reversal before dropping any meaningful new
state. Roll back from an offline backup and verify actual Git refs before
reopening the host.
