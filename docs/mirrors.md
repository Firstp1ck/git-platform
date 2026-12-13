# Repository mirrors

An owner wants to keep a project on two Git servers. A **pull mirror** brings
history here. A **push mirror** sends history to the other server. Each link
has one source of truth. The owner can check the proposed changes, sync once,
set an interval, pause or remove the link. Removing a link leaves both copies
intact. A sync never runs inside the owner's HTTP request or the Git push.

## Start a mirror

1. Ask the operator to enable a connection and run the worker for this
   repository. The web service and worker need the same data directory
   and [connection settings](#network-and-configuration).
2. In **Settings → Mirrors**, choose **Add mirror**. Pick the direction,
   destination, branches and schedule. Start with Preserve and manual sync
   if the destination already contains work. The
   [CLI guide](../cli/README.md#mirror-a-repository) covers the same steps.
3. Request a preview. When the worker has checked both ends, refresh
   Mirrors. Verify the source, destination and proposed changes. Approve
   only if everyone at the destination may read the entire selected history.
4. Refresh after the next worker run. Check the result and compare the
   branch tips before relying on the copy. A queued request only confirms
   that the host recorded your action.

[Forgejo](https://forgejo.org/docs/latest/user/repo-mirror/) starts pull
mirrors during migration and supports push mirrors on existing projects.
Its push filters can match patterns. [GitHub's guide](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository)
uses a separate mirror clone and periodic Git commands. Here the host
runs the schedule. Choose exact branch names or all branches. A link
can also bring updates into an existing repository under Preserve.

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
  canonical HTTPS URLs unique per repo (host plus path, ignoring a final
  .git for duplicate detection). Operator avoids chains and self
  destinations. New mirrors start in preview. Approval covers future changes
  within the displayed selection. Pause stops future runs. Resume requires
  a fresh preview and approval. Remove and recreate to change the selection,
  recipient, approval identity or repository mode.

### How the worker chooses updates

Count every nonremoved link against the limit. Compare the union of
selected source refs and saved refs, including tombstones for deletions.
Ignore other destination refs after the initial Exact emptiness check.
Apply this table from top to bottom. One conflict blocks the entire batch.

| First match | Preserve | Exact |
| --- | --- | --- |
| Explicitly requested branch absent, never synced | Stop with missing_source | Same |
| Both ends identical, including both absent after manual alignment | Record convergence | Same |
| Saved entry exists and destination differs from it | Stop for independent changes, even a rollback | Same |
| Verified baseline exists, no saved entry for this name, destination exists at a different ID | Stop for independent changes, even a fast-forward | Same |
| Source exists, destination absent | Create | Create |
| Source absent, destination matches saved | Stop for deletion | Delete subject to safeguards |
| Branch advances by fast-forward | Advance | Advance |
| Divergence or changed tag | Stop for conflict | Rewrite only if destination equals a previously verified non-null saved ID |

Save the verified selection only on whole-batch success, including no-ops.
If a new destination ref appears after a tombstone, apply the same drift
rule. To resolve a conflict, inspect and align the two copies manually
before requesting another preview. Manual alignment never treats a ref
that vanished on just one side as converged.

Reject a destructive empty-source sync. Protect main and the destination
default branch from deletion. For push, also read upload-pack discovery
to determine HEAD. Hold branch deletions if that default is unknown.
Require the owner to confirm that the remote itself protects its current
default against deletion, including concurrent default changes. Exact pull
requires explicit confirmation that the source account sees every branch
and tag, since a server can hide a ref without deleting it. The source
advertisement defines the mirrored set. If either condition cannot be
guaranteed, use Preserve. Never override local protected branches
(including absent protected branches) or remote receive policy.

Example. A first sync to a new empty destination has succeeded. Both main
branches are at A and both release branches at R.
The source advances main to B and removes release. Preserve reports a
conflict and leaves main at A. The Exact mirror with this verified baseline advances
main to B and deletes release only if the destination still has A and R.
If someone independently advanced release to S, both policies stop.
A destination-only branch named notes is unaffected throughout. If a later
source branch named notes appears under all-branches selection, its ID must
match the independent branch or the batch stops. Only the first Preserve
sync may fast-forward an existing branch without a saved entry. Remember
whether a baseline exists even when its verified selection is empty.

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
visibility generation, mode, store, configuration revision, approval,
selection, current refs and protections at final admission. No Git or network
work under a SQL transaction.

Before any mutation commit an attempt with immutable before/after ref IDs
and authority. Once admitted, an attempt may finish even after a stop.
Reject controls while a mutation is in progress. Use one atomic update with explicit old IDs
locally and expected destination IDs on push. A single changed ref needs
only its individual old-ID check. For multiple changed refs require the
remote atomic capability. See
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
the timer. Without configured remotes, the timer runs no network jobs.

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
  an empty string. Available means the saved binding, owner,
  visibility version, mode and store still match and the connection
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
- POST M/{mirror_id}/reconnect for paused links only. Send version,
  url, revision, username, token and confirm=preview plus request_id.
  Require the same URL, owner, repository ID, mode, store, visibility
  generation, direction and connection type. Operator links must keep
  their name and present the new matching revision, with credentials
  empty. For custom connections revision stays empty. Bind the new
  credentials, queue a fresh preview, keep the baseline and invalidate
  all prior approvals. Never restore old credentials by replay. Return
  {ok:true}. A changed URL requires a new link.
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
  link cap (413). Unknown child gets 404 not_found. Pause and removal always work for idle links.
  A paused link can also reconnect after credential rotation. Reject controls during checking or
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

Check the repository name at creation. A rename keeps the same ID and owner.
Persist mode_version on every link. For ordinary modes require that version
to match whenever checking availability, preview, approval, reconnect,
admission or recovery. Public → Hybrid → Public changes this counter even
when visibility_version stays unchanged. For Hybrid check mode_version at
creation and bind the opaque public store thereafter. Editing direct write
rules keeps the store, while leaving and returning to Hybrid replaces it.
Always check mode, store and visibility_version. A mode or visibility
round trip invalidates prior authority. Block
entry to Hybrid until all incoming mirrors are removed. Enforce that
exclusion in SQL and at admission. A stale outgoing link can be removed.
Keep the latest 20 completed attempts per link and any pending attempt.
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
mode transitions must wait for unresolved admitted local writes.
Fence other repo writers at the shared merge reconciliation entry while
an admitted local mutation is unresolved. Apply the same check inside
`refresh_discovery` before receive reconciliation, including with
`--accept-gap`. Report the affected ID and direct the operator to
`sync_mirrors REPO_ID`. Recovery holds the writer
lock, repairs the observation, then resolves the attempt. Standard push
observation, language refresh and later workflow scans apply. Do not
synthesize other webhook or automation events. A push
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

The operator can enable either or both connection types. With neither
configured, owners cannot create a connection. The web process needs
access to the configuration even when the worker runs separately.

For example, to offer owners custom connections, use a dedicated private
directory owned by the service account on the same host. Run the following
from `backend/` as that account, outside any existing server process.
Set the same absolute path in the service environment before starting it.

```bash
export GIT_PLATFORM_MIRROR_VAULT="$HOME/.local/share/git-platform-mirror-vault"
install -d -m 0700 "$GIT_PLATFORM_MIRROR_VAULT"
uv run --locked python manage.py sync_mirrors 7
```

Replace 7 with the local repository ID. Run the last command on a timer
for each participating repository. The timer frequency determines how
soon a queued preview, manual sync or push trigger is picked up. Starting
the web service alone leaves requests queued. Keep the credential
directory outside backups and use a dedicated token with only the access
the direction requires.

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
unreferenced secrets following rollback or removal. After interruption,
stop the server and workers before checking for orphan files. Compare
the opaque filenames in this dedicated directory with the result of
`SELECT credential FROM hosting_mirror WHERE credential <> ''` on the
current database. Remove only confirmed orphans after checking for
other installations using that directory. Keep operator credentials separate.
A malformed operator file must not block valid custom connections.

Accept only canonical https:// plus a lowercase DNS hostname, port 443
implicit, then a simple absolute repository path as for hooks with at
least one named segment and no trailing slash. Reject a path containing
the reserved /git/spaces/{id}/{32-hex-name} route with or without .git,
including under a path prefix, on every host and in either direction.
Apply this before collecting or submitting credentials in both clients,
during operator file and request validation (including reconnect), and
before any worker connection. Use 400 invalid_input for a submitted
reserved URL. An independent host can expose arbitrary history at another
address. Only use endpoints you trust to serve the intended repository.

For custom connections require a fully qualified name. Resolve in the
worker within the deadline. Reject failed or empty lookups and the entire
answer if any address is non-global or special. Accept multiple global
addresses, including mixed IPv4 and IPv6. Pin one approved address for
the entire attempt. Require TLS verification for the original
host. Limit egress to that exact Smart HTTP repository's discovery and
Git service requests, including when a peer offers other URLs. Never
follow dumb HTTP fallbacks, alternates or redirects. Limit to SHA-1,
1,000 advertised branches and tags on each side, 1 MiB listings and
64 MiB packs. Refuse overflow without applying a truncated selection.
Use Git Smart HTTP v0 over direct, pinned TLS with bounded requests
to info/refs and upload-pack or receive-pack only. Python owns the
network boundary. Use Git plumbing for pack construction, indexing and
verification. Never disclose unrelated local tips as haves. Request only
selected history. For incremental pulls, advertise only previously
verified branch tips that still match the same local branches. For pushes,
omit history behind a verified destination tip only when that branch
advances by fast-forward. Staging and independent verification can still
require a full pack of the selected history. Even a small update can hit
the 64 MiB limit on a large repository.

Reject symbolic local branches or tags, non-UTF-8
or invalid ref names, names over 255 bytes after the namespace, and tags
that do not point directly to a commit. Treat advertised remote refs as
direct IDs. Test-only code may inject an address and trust root in process.
No mirror work or project writer lock for an empty queue without active
triggers. An operator who changes a pinned address must update the file
and ask the owner to reconnect.

### CLI and web

Use these commands with the existing global flags, account selection,
JSON and exit conventions. Every write accepts optional --request-id UUID.
Use list to review connection settings. Print the nonsecret binding flags
for reuse, current versions, review digests, proposed changes and counts.
Submit the exact reviewed values on add, reconnect and retries. Never fetch
replacement values at submission time. Web forms keep the reviewed snapshot
until a refresh requires fresh confirmation.
Write output is the API receipt. Print warnings to stderr even in JSON mode.

```text
gp mirror list ID
gp mirror add ID (pull|push) --repository OWNER/NAME --mode MODE --mode-version N
    --visibility-version V --url URL [--remote NAME --revision SHA256 | --username USER --token-stdin]
    (--all-branches | --branches LIST) [--tags] [--interval SECONDS] [--on-push]
    [--exact --new-destination] --confirm-preview
gp mirror reconnect ID LINK --version N --url URL [--revision SHA256 | --username USER --token-stdin] --confirm-preview
gp mirror approve ID LINK --version N --digest SHA256 (--confirm-sync | --confirm-exact)
gp mirror (preview|sync|pause|remove) ID LINK --version N
```

Offer the same reconnect workflow in Settings. An operator link requires
both name and revision on add and the reviewed revision on reconnect.
Refuse a changed URL. Custom links omit both flags. Warn that
all branches on Hybrid includes published review branches before merge.
Use noninteractive bounded stdin for the remote token, stripping a single
line ending. Never read it from arguments. Default to Preserve, manual,
no tags and no trigger. Exact and new-destination require each other.
Explain 404 not_found for missing mirror routes without affecting other commands.
Use static errors for sensitive requests, including malformed responses.

Add the owner-only Mirrors tab at ?tab=mirrors. Preserve other settings
if the mirror routes are missing. Provide accessible direction and
connection choices, branch selection, tag scope, intervals, trigger,
review and separate consent for destructive changes.
Show a link to create a new repository for Exact
pull and instruct push owners to create an empty remote. Link credentials
only to the entered URL. Use a masked input, clear it on submission and
on endpoint or context changes and never retain it in browser storage,
URLs, telemetry, errors or retry drafts. Preserve nonsensitive drafts.
On uncertain submission ask the owner to refresh and inspect the list.
Keep selected names and history warnings visible at confirmation. On
conflict discard stale confirmation and refresh. Clear private results
immediately on permission loss. Provide manual refresh and useful empty,
pending, failed and unavailable states. Support keyboard and phone widths.
