# Repository mirrors

An owner wants to keep a project on two Git servers. A **pull mirror** brings
history here. A **push mirror** sends history to the other server. Each link
has one source of truth. The owner can check the proposed changes, sync once,
set an interval, pause or remove the link. Removing a link leaves both copies
intact. A sync never runs inside the owner's HTTP request or the Git push.

## Scope and consent

Choose an existing repository, including an empty one. Use **Settings →
Mirrors** or `gp mirror`. Show both endpoints, direction, mode, selected
branches, tags, schedule and conflict policy before saving. Warn that every
selected tip includes its entire reachable history and that anyone with
access at the destination may read it. Pulling into a public project makes
that history public. Sending a private project requires the same explicit
confirmation. No sync until the owner has reviewed a worker preview.

- Support pull and push for ordinary repositories. Hybrid supports outgoing
  replication from its public store only. Never use a private space as an
  endpoint. Incoming replication into Hybrid would bypass the gateway, so
  refuse it in every client and on the server.
- Select all branches or up to 32 exact branch names. Tags are a separate
  opt-in covering all tags, including commits outside selected branches.
  Transfer only refs/heads and opted-in refs/tags, preserving object IDs and
  annotated tags. Exclude other refs, including proposals and merge evidence.
  Leave HEAD and default branch settings alone. No issues, PRs, releases,
  submodule repositories or LFS payload transfer.
- The local repository stays usable. Allow one pull or up to eight pushes
  per repo, including paused links, without combining directions. Keep
  configured HTTPS paths unique per repo. Operator avoids chains and self
  destinations. New mirrors start in preview. Approval covers future changes
  within the displayed selection. Pause stops future runs. Resume requires
  a fresh preview and approval. Remove and recreate to change the selection,
  recipient, approval identity or repository mode.
- Default **Preserve** allows creation and branch fast-forwards only. A
  changed tag, divergent tip or source deletion leaves the whole batch
  untouched and reports conflicts. Ignore destination-only refs never seen
  at the source. A missing destination ref previously synchronized counts as
  drift. A missing source branch explicitly requested but never found must
  be reported. Never treat a failed or incomplete listing as an empty source.
- Optional **Exact** follows source rewrites and deletions only on refs
  already synchronized by this link. Require a separate destructive
  confirmation. Protect unrelated destination-only refs, pre-existing
  divergent history, and changes made independently at the destination,
  even in Exact. A newly selected destination may already match the source
  or be its ancestor. Save the last verified source map on success including
  no-ops. If destination differs from both the saved value and the current
  source, stop for inspection. To resolve, align manually or remove the
  link and review a replacement. Never delete main or the remote default
  branch. Reject a destructive empty-source sync. Never override local
  protected branches or remote receive policy.

Example. Both main branches start at A and both release branches at R.
The source advances main to B and removes release. Preserve reports a
conflict and leaves main at A. An already approved Exact mirror advances
main to B and deletes release only if the destination still has A and R.
If someone independently advanced release to S, both policies stop.
A destination-only branch named notes is unaffected throughout.

## Remotes

Follow the approved destination pattern in [Integrations](integrations.md).
An operator registers each endpoint for a single numeric repository ID and
direction. Bind its entire configuration including credential and generation
to an opaque revision using the installation secret and a distinct domain.
Changes require new approval. Keep the configuration outside the data and
web roots in a service-owned 0600 file. Expose only approved name, clean
HTTPS repository URL, direction and revision to the unrestricted owner.
No pasted credentials in repository settings, receipts, audit or commands.
Rotation, missing files and invalid configuration block sync while leaving
inspection, pause and removal available.

Use a pinned HTTPS host and address with certificate verification. Allow
authenticated pull and push and anonymous read. Restrict Git to the approved
Smart HTTP service, path and origin. Disable redirects, proxies, ambient
credentials, prompts, repository hooks, alternate transports and recursion.
Never pass a credential in argv, the URL, a persistent Git config or logs.
Bound process groups, transfer sizes, ref counts, listings, output and wall
time. Test with disposable loopback Smart HTTP and a test CA via test-only
injection. Never contact a real project during verification.

## Admission and recovery

Use a bounded management command run by an operator timer, following the
workflow and delivery conventions. Manual requests enqueue work. An
optional push trigger notices changed selected public branch or tag tips
on the next scan, including a merge. Coalesce rapid pushes. Also support
manual-only, hourly, six-hourly and daily schedules. Expose the last check,
next due time, result, counts, bounded examples and a recovery action. A
worker outage leaves pending work visible.

Use a separate nonblocking mirror lock per repo to serialize workers and
recover interrupted attempts. Perform network reads in a fresh isolated
bare store outside the repository writer lock. Verify selected history and
construct only the permitted object closure. Keep remote credentials away
from local Git. Never use blanket mirror refspecs. Take the project writer
lock for consistent local snapshots and final local writes, reusing merge,
proposal and pending receive reconciliation. Recheck owner, repository ID,
name, visibility and mode generations, configuration revision, approval,
selection, current refs and protections at final admission. No Git or network
work under a SQL transaction.

Before any mutation commit an attempt with immutable before/after ref IDs
and authority. Once admitted, an attempt may finish even after a stop.
Show this in control responses. Use one atomic update with explicit old IDs
locally and atomic push with expected destination IDs remotely. See
[Git's push options](https://git-scm.com/docs/git-push). If unsupported,
fail without falling back to partial writes. Integrate local updates with
pending receive observations and language invalidation. Verify the result
before reporting success. On lost acknowledgment, interrupted work or an
uncertain outcome, compare both ends against the durable plan. Never retry
destructive updates blindly. Pause on unresolved drift, and distinguish
verified convergence from a confirmed transport acknowledgment.

Keep a single owner for each data model, enforce SQL state and uniqueness
constraints, and guard downgrade while records or receipts exist. Back up
offline with workers stopped. Disarm mirrors after restore before restarting
the timer. Existing hosts with no configured remotes run no network jobs.
