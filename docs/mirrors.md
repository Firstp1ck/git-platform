# Repository mirrors

An owner wants to keep a project on two Git servers. A **pull mirror** brings
history here. A **push mirror** sends history to the other server. Each link
has one source of truth. The owner can check the proposed changes, sync once,
set an interval, pause or remove the link. Removing a link leaves both copies
intact. A sync never runs inside the owner's HTTP request or the Git push.

## Scope and consent

For **Preserve**, choose an existing repository, including an empty one.
For **Exact**, create a separate empty destination with no README, license,
branches or tags. Create it here for pull and on the other host for push.
Keep the original project and earlier mirrors intact. Git can establish
whether a remote currently advertises refs, not when someone created it.
Require the owner to attest that it is a new dedicated repository. Check
the entire destination branch and tag listing, even with filters, both
during preview and immediately before the first transfer. A populated
destination always refuses initial Exact setup. Never offer in-place
conversion from Preserve. A new pull destination defaults to Private.

Use **Settings → Mirrors** or `gp mirror`. Show both endpoints, direction, mode, selected
branches, tags, schedule and conflict policy before saving. Warn that every
selected tip includes its entire reachable history and that anyone with
access at the destination may read it. Pulling into a public project makes
that history public. Sending a private project requires the same explicit
confirmation. Only an owner may request a preview. The worker reads both ends to
prepare it. Explain before submission that even this read contacts the
remote and may send a credential. Require separate approval to transfer.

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
  or be its ancestor in Preserve. Exact starts empty. Save the last verified
  source map on success including no-ops. Keep tombstones for previously
  synchronized deletions so later scans distinguish a removed branch
  from a misspelling. If destination differs from both the saved value and the current
  source, stop for inspection. To resolve, align manually or remove the
  link and review a replacement. Never delete main or the remote default
  branch as advertised at admission. For automatic Exact push deletions
  require confirmation that the remote itself protects its current default
  branch against deletion, including concurrent default changes. Exact pull
  requires explicit confirmation that the source account sees every branch
  and tag, since a server can hide a ref without deleting it. The source
  advertisement defines the mirrored set. If either condition cannot be
  guaranteed, use Preserve. Reject a destructive empty-source sync.
  Never override local protected branches or remote receive policy.

Example. A first sync to a new empty destination has succeeded. Both main
branches are at A and both release branches at R.
The source advances main to B and removes release. Preserve reports a
conflict and leaves main at A. The Exact mirror with this verified baseline advances
main to B and deletes release only if the destination still has A and R.
If someone independently advanced release to S, both policies stop.
A destination-only branch named notes is unaffected throughout.

## Operator remotes

Follow the approved destination pattern in [Integrations](integrations.md).
An operator registers each endpoint for a single numeric repository ID and
direction. Bind its entire configuration including credential and generation
to an opaque revision using the installation secret and a distinct domain.
Changes require new approval. Keep the configuration outside the data and
web roots in a service-owned 0600 file. Expose only approved name, clean
HTTPS repository URL, direction and revision to the unrestricted owner.
Owners never supply credentials for these preconfigured remotes.
Rotation, missing files and invalid configuration block sync while leaving
inspection, pause and removal available.

## Owner connections

Also let owners enter an HTTPS repository URL and optional dedicated
username and access token. A service-owned private directory outside the
data and web roots enables this option. Keep each credential in its own
0600 file there. This is a plaintext operator trust boundary. Record only
an opaque file identifier and keyed binding in the database. Remove access
to the credential when removing a mirror. Never echo it back, store it in
client settings or put it in a retry command. An exact replay binds the
credential by keyed digest. Avoid accidental token submission to a different
account or host. Keep all outbound requests in the operator worker.

## Transfer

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
optional push trigger notices changed selected branch or tag tips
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
Reject controls while a mutation is in progress. Use one atomic update with explicit old IDs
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

## API v1

Use the [wire examples](fixtures/mirrors.json). M means
`/api/v1/repos/{id}/mirrors`. All routes require an active unrestricted
repository owner with normal CSRF or account bearer authentication. Recheck
before returning private data and inside each final write transaction.
Use existing 401, 403 and concealed 404 rules. All POSTs use exact string
fields, a canonical UUID request_id and the shared Receipt namespace.
Replace credentials with a domain-separated keyed digest before computing
the receipt hash. After authorization, replay an identical request before
checking mutable state. A changed payload gets 409 request_id_conflict.
No external request on any API route. Catalog reads are owner object reads
with generic access, writes are owner receipt operations with client false.

- GET M has no query. Return exactly the list example shape. Configuration
  describes the operator file (ready, absent, invalid). Custom independently
  indicates owner connection support. Remotes are scoped to the repository,
  sorted by name. Include only push choices on Hybrid. Show nonremoved
  links by ascending ID. Empty lists are valid. For a custom link remote is
  an empty string. Available means the saved binding, repository name,
  visibility version, mode and mode version still match and the connection
  configuration is usable. It makes no claim about network reachability.
- POST M creates a link and queues a read-only preview. Return 200 {id}.
  Bind repository owner/name and current generations as shown. Supply
  either the four exact remote fields from GET (name sent as remote,
  username and token empty), or an owner URL with remote and revision
  empty. Custom basic auth requires both username and token or neither.
  Username uses 1–128 ASCII letters, digits, hyphen, period, underscore,
  plus or @. Token is 1–4096 printable non-space ASCII characters.
  Branches is * or a comma-separated list of unique Git branch names
  without whitespace, commas or wildcard characters, each at most 255
  UTF-8 bytes. Sort in responses, using [] for all. Use yes/no for tags
  and on_push. Only push accepts on_push=yes. Interval is one of 0, 3600,
  21600 or 86400 seconds, independent of on_push. Confirm preview for
  preserve and new for exact. Exact requires an owner declaration of a
  dedicated new destination. The worker enforces emptiness even if the
  owner supplied a false declaration.
- POST M/{mirror_id}/approve queues the first or resumed sync. Require
  the current review version, full digest and confirm=sync for Preserve or
  confirm=exact for Exact. Show the complete scope and warn about future
  automatic transfers. Exact confirmation includes rewrites, deletions
  and the direction-specific default branch or source visibility requirement.
  Recompute the reviewed plan before the first admitted write. On changes,
  return to review with a new digest or pause on conflict. Approval covers
  later eligible updates until interrupted.
- POST M/{mirror_id}/preview queues a fresh read-only preview from review
  or paused. POST M/{mirror_id}/sync queues an active mirror now. POST
  M/{mirror_id}/pause cancels pending work, discards approval and holds
  the baseline. POST M/{mirror_id}/remove retires any idle or queued link
  and leaves all refs intact. Each takes only version plus request_id.
  All control writes including approve return 200 {ok:true}. Read M again
  for status. Never infer a finished sync from this receipt.
- After replay check syntax (400 invalid_input), limits (413 limit_exceeded),
  repository identity, generation or link version and review digest (409
  mirror_changed), state and direction (409 mirror_unavailable), binding
  (409 destination_changed), duplicate URL (409 mirror_exists), then
  link cap (413). Unknown child gets 404 not_found. Only pause/remove
  survive an unavailable binding. Reject controls during checking or
  syncing with 409 mirror_busy. Tell the owner to let the worker finish
  or run recovery before retrying. A timeout may have changed the other
  server. Do not convert it into a successful pause or removal.

### Status and scheduling

Versions are positive integers incremented on state changes. Send decimal
strings without leading zeros for request versions, with 0 valid for
visibility_version. All IDs and counters use safe JSON integers. Time
fields use UTC with optional milliseconds and Z, or null when unknown.
The result starts at none. Keep the latest result until a new one replaces
it. Checked_at records completion and next_at the next interval check for
an active periodic link. A queued link runs at the next worker invocation.

| State | Owner action or worker transition |
| --- | --- |
| preview_queued | Wait for the worker or pause/remove |
| checking | Worker computes a preview without updating either server |
| review | Inspect changes, approve, preview again or pause/remove |
| sync_queued | Wait for the worker or pause/remove |
| syncing | Worker checks and applies an approved plan |
| active | Sync now, pause or remove |
| paused | Resolve the cause, request another preview or remove |

Only review has a non-null digest, lowercase SHA-256 over the complete
canonical plan including binding, selection, generations and before/after
IDs. Include all proposed changes, even beyond the displayed examples.
Result codes are none, preview, synced, unchanged, verified, conflict,
protected, not_empty, missing_source, unavailable, remote_error, limit,
interrupted, uncertain and restored. Verified means the destination matches
after an interruption without a reliable acknowledgment. Failed attempts
pause the link. Display a fixed recovery hint for each cause. Show at most
25 changes sorted by full ref, with total counting all changes. Each uses
action create, advance, rewrite, delete or conflict and nullable before
and after IDs (lowercase 40 hex). Never render remote text as markup or
terminal control characters.

Run `manage.py sync_mirrors REPO_ID` from a timer. Process each of at most
eight links once, with a per-link deadline of 120 seconds. Manual-only
links wait for explicit requests. On-push compares a local snapshot with
the last verified selection at each scan. Do not contact a remote on an
unchanged scan unless a timer or manual request is due. A successful sync
sets the next interval from completion. No implicit network retry. Report
link IDs, states and static results, never URLs, credentials or Git output.

### Storage and recovery

Use additive migration 0015 after 0014. Guard reversal on retained links,
attempts or mirror receipts. Enforce repo and owner foreign keys, enum
checks, positive versions, unique active URL per repo and at most one
unresolved attempt per link. Persist the immutable binding and scope, a
verified baseline separately from the current review plan, and a durable
attempt identity. Preserve the previous baseline through a failed check
or pause. Store a separate internal removed state. Audit setup, approval,
pause, resolution, removal and offline disarm with link IDs and safe labels.
Guards must cover replacement via unique keys. No SQL transaction spans
Git or network I/O.

The worker claims a queued or due row under a short transaction and
retains the mirror lock through result recording. Only after final
validation may it record an admitted mutation. For pull, also insert
PendingReceive under the project lock before local publication. Internal
mode transitions must wait for unresolved admitted local writes. A push
uses only the isolated selected snapshot after admission. It can finish
through later mode changes, without reading more from the project.
Inherit applicable locks in mutating Git children. Avoid retaining a
repository writer lock while waiting on an external server.

On the next worker run after interruption, recover before new work.
Unadmitted checks pause as interrupted. For admitted changes, inspect
the original destination and exact planned IDs once, repairing pending
local observations first. All-after with intact objects advances the
baseline to the recorded selection and pauses as verified. All-before
pauses as interrupted. Mixed, unreadable, stale lock, missing object,
changed binding or unprovable results pause as uncertain. Never remove
Git lock files automatically. Record the uncertainty, preserve the old
baseline and require inspection and fresh approval. No mutation on
recovery. A preview must never authorize overwriting independent changes.
An unavailable configuration cannot redirect recovery. Restore offline,
run `manage.py disarm_mirrors` with services and timers stopped to pause
all links, void approvals and mark unresolved admissions uncertain. Other
links show restored. Repeat safely. A restore cannot recall earlier sends.

### Network and configuration

GIT_PLATFORM_MIRRORS names the operator file. Use the [hook file rules](integrations.md#selecting-a-destination)
including safe file access, size, 32 entries, name, numeric generation,
host, port, path and globally routable pinned address validation. Use
a top-level remotes array. Each row has exactly name, repo_id (positive
integer), direction, generation, host, port, address, path, username and
token. Use the same credential grammar as custom URLs. Bind the complete
canonical row by HMAC with the installation key and prefix gp-mirror-v1.
Names are unique. Validate the entire file before use.

GIT_PLATFORM_MIRROR_VAULT names the optional separate credential directory.
Require a canonical absolute nonsymlink service-owned 0700 directory
outside DATA, WEB_ROOT and checkouts. Use opaque random names, exclusive
no-follow creation and durable writes before registering new credentials.
Recheck ownership, mode, binding and file identity before use. Clean up
unreferenced secrets following rollback/removal and document offline
cleanup after interruption. Keep the operator's credentials separate.
A malformed operator file must not block valid custom connections.

Accept only canonical https:// plus a lowercase DNS hostname, port 443
implicit, then a simple absolute repository path as for hooks with at
least one named segment and no trailing slash. For custom connections
require a fully qualified name. Resolve in the worker within the deadline,
reject any non-global, special or ambiguous answer and pin an approved
address for the operation. Require TLS verification for the original
host. Limit egress to that exact Smart HTTP repository's discovery and
Git service requests, including when a peer offers other URLs. Never
follow dumb HTTP fallbacks, alternates or redirects. Limit to SHA-1,
1,000 advertised branches and tags on each side, 1 MiB listings and
64 MiB packs. Refuse overflow without applying a truncated selection.
Tests may inject a local address and trust root in process only.

### CLI and web

Use these commands with the existing global flags, account selection,
JSON and exit conventions. Every write accepts optional --request-id UUID.
Read connection settings before create and bind the reviewed repository
and remote fields. A repeated write must never silently target a replacement.
List prints current versions and review digests, proposed changes and counts.
Write output is the API receipt. Print warnings to stderr even in JSON mode.

```text
gp mirror list ID
gp mirror add ID (pull|push) (--remote NAME | --url URL [--username USER --token-stdin])
    (--all-branches | --branches LIST) [--tags] [--interval SECONDS] [--on-push]
    [--exact --new-destination] --confirm-preview
gp mirror approve ID LINK --version N --digest SHA256 (--confirm-sync | --confirm-exact)
gp mirror (preview|sync|pause|remove) ID LINK --version N
```

Use noninteractive bounded stdin for the remote token, stripping a single
line ending. Never read it from arguments. Default to Preserve, manual,
no tags and no trigger. Exact and new-destination require each other.
For an older host, explain 404 not_found without affecting other commands.
Use static errors for sensitive requests, including malformed responses.

Add the owner-only Mirrors tab at ?tab=mirrors. Preserve other settings
on older hosts. Provide accessible direction and connection choices,
branch selection, tag scope, intervals, trigger, review and separate
destructive consent. Show a link to create a new repository for Exact
pull and instruct push owners to create an empty remote. Link credentials
only to the entered URL. Use a masked input, clear it on submission and
on endpoint or context changes and never retain it in browser storage,
URLs, telemetry, errors or retry drafts. Preserve nonsensitive drafts.
On uncertain submission ask the owner to refresh and inspect the list.
Keep selected names and history warnings visible at confirmation. On
conflict discard stale confirmation and refresh. Clear private results
immediately on permission loss. Provide manual refresh and useful empty,
pending, failed and unavailable states. Support keyboard and phone widths.
