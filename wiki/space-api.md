# Using a Hybrid repository

Use this API to create [private spaces](private-spaces.md) in a Hybrid
repository. Each space shares its branches, files and reviews with one
group. Create a separate space for a different group. The public remote
never serves space history, even to its owner.

## Wire conventions

Use the existing origin, sessions, CSRF, bearer authentication and error
envelopes. The [examples](fixtures/spaces.json) define exact response
keys. R means `/api/v1/repos/{id}`, S means `R/spaces/{name}`. The name
segment is a server-generated 32-character lowercase random hex ID.
Use the same opaque format for plan IDs. Interpolate only canonical
positive decimal resource numbers (at most 18 digits). Each space has
its own counters. An unknown or inaccessible space returns 404 not_found.
Use unrestricted account credentials on all new operations except the
readable mode view and browser-only issuance. Always reauthorize, including
on replay. Permission loss clears the relevant private view. Never fall
back to the public equivalent.

Unless specified, use HTTP 200 and string request fields. POSTs include
a fresh request_id UUID except plan preview and credential issuance.
Bind receipts to actor, endpoint and exact payload, including the UUID,
audience version and any file digest. Never replay after loss of current
authority. Return 409 request_id_conflict on different input. Replay a
committed result before testing stale versions. Return 400 invalid_input
for malformed values, 403 forbidden for inadequate rights, 409
space_changed for a stale audience, 409 revision_changed for stale PR
state or tips, 409 mode_changed for a stale mode, 409 plan_changed for
expired or invalidated decisions, 409 policy_conflict for conflicting
restrictions, 413 limit_exceeded for bounds and 503 service_unavailable
for unresolved work. Preserve existing credential and Git errors.
Clients retain exact requests on uncertain writes and offer explicit
retry. A new decision requires a new request ID. Times use existing UTC
serialization. Lists are bounded by 1,000 records, with 413 on overflow
unless a smaller bound or a recent window is specified.

Keep the v1 catalog and its existing responses compatible. Add all new
operations using the existing placeholders and descriptors. Use read for
mode GET, session for issuance and account for other operations. Only
mode GET is open to the generic client. Register plan preview with replay
none, issuance with issuance, binary upload with $bytes and the remaining
writes with receipt. Keep the new private reads off generic clients even
if a server offers them. If the mode endpoint returns 404, preserve
ordinary workflows, explain unavailability on explicit new actions and
never downgrade a requested Hybrid creation to Public.

## Creating and switching

`POST /api/v1/repos` with just a name creates a private repository.
To choose the mode, send `POST /api/v1/repositories` with `name`, `mode`
(`private`, `public` or `hybrid`) and `request_id`. The server creates the
empty repository and its mode together and returns `{id}`. A new Hybrid
repository blocks direct public pushes until the owner sets the write scope.

`GET R/mode` returns the [mode details](fixtures/spaces.json). The
`enabled` flag reports whether the installation supports Hybrid storage.
It can be true for a Private or Public repository. Check `mode` for the
repository's setting and `can_create` for permission to create spaces.
Only an owner sees delegates. Only authorized public writers see branches
and paths. Use empty arrays otherwise. Acknowledgment applies to one
writer and one version. For a Hybrid project require it before direct
public writes. Confirming a scope also acknowledges it for its owner.
GET R/spaces returns items visible to the account, empty for an outsider.
GET S returns the detail example for an active space, including the actual audience, the user's own Git
credentials without secrets and all active or paused sharing rules.
Use only the effective role for user actions. Seat source is owner,
direct, delegation or team. team is the team slug or null. An owner
always has access to active spaces. Show sealed spaces only to the
owner in the list after returning to Hybrid. No sealed detail or Git access.
A space in a project with a different mode returns 404. Use null for
space in project plan responses. readers lists usernames and details
is an array of strings, including exact inputs and consequences. Show
the people affected by a team change. Never include a secret in a plan.
Return publishers as {user,base} rows for explicit per-target delegations. Owner authority
is implicit. A manager can see those assignments for their space.
All active members can inspect the current audience and sharing rules.
Use the role values owner, manager, contributor, reviewer and viewer.
State values for private PRs are open, closed and merged. Audit actor can
be null for operator events. The public_oid field may be null until a
public commit is prepared. No private endpoint accepts anonymous access.

All management changes use the same review step. POST R/space-preview
with action, space (empty for project operations) and input, a string
holding a JSON object with the fields below. Parse strictly, including
duplicate keys. The response identifies the actor, target and complete
decision. Show the returned details as inert text and lists before
confirmation. Never interpret HTML or execute a returned command.
The server stores a private immutable plan for 15 minutes, at most 64
live plans per actor. Bind its SHA-256 to the complete canonical decision,
including identity, originating credential, target IDs and names,
permissions, current versions, teams, exact affected people and history,
tips where relevant, rule settings and input. Return the digest as opaque
confirmation evidence. POST R/space-confirm with plan, sha256 and request_id
only. Verify authority and exact current decision again under lock. Return
{ok:true,space}, with the resulting space ID or null for project actions.
Repeating the same confirmed plan cannot apply it twice. Retain confirmed
receipts beyond plan expiry. No other action can use its digest.

| Action | Input fields | Decision |
| --- | --- | --- |
| mode | mode, name, seal | Owner types current owner/name. seal is a sorted comma-separated list of every active space ID on exit, empty otherwise. Name each retained space in preview. Reject silent exits. Require explicit whole-project publication warning for changes from Private. |
| scope | branches, paths | Owner replaces direct public write scope. Both are arrays. Exact branches, literal paths and directory prefixes ending in /. Empty lists deny. Never accept a wildcard. Changing scope resets writer acknowledgments. |
| acknowledge | none | Writer accepts the current public write destination and scope. |
| delegate | user, enabled | Owner grants or removes co-maintainer rights for a current project writer. enabled is a JSON boolean. |
| create | name, base | Owner or co-maintainer creates one space. name is 1–80 printable characters. base is empty for unseeded work or an exact public branch copied at its reviewed tip. |
| invite | user, team, role | Set one direct seat or the reviewed current team seats, exactly one nonempty selector. Owner alone can appoint a manager, who must be a delegated co-maintainer. Otherwise viewer, reviewer or contributor. |
| consent | token_id | Active holder accepts this exact audience and publication policy for one existing write token. |
| remove | user | Remove all seats for this person in this space. Keep the owner. Invalidate Git credentials and affected rules. |
| restore | none | Owner restores a sealed space to owner alone after reviewing its history. No old grant, rule or credential revives. |
| publisher | user, base, enabled | Owner delegates or revokes publication authority for one manager and public branch. enabled is a JSON boolean. |
| copy | file_id, destination | Manager of both copies an active upload into a different space of the same project. Show both audiences, name, byte count and digest. |
| rule | branch, base, paths, pushers, additions, deletions | Activate a new revision on an existing private branch and public base. paths and pushers are nonempty arrays. additions and deletions are JSON booleans. |
| pause | rule_id | Stop future exports. Allow the owner, manager or authorizing publisher to pause. |

Other input fields are strings. Public scope and automatic publication are
independent. Never authorize direct pushes to managed review refs. Use a
positive list for each scope and no implicit private path mappings derived
from other audiences. In this release a space itself is the retained
reader boundary. A narrower restriction needs a separate space. Block
cross-space Git imports of private history. An approved independent copy
of a standalone upload is a fresh explicit disclosure. Record its own
audience decision. New invites must disclose all retained material.

## Files, branches and private reviews

GET S/files returns {items} newest first. POST S/files uses the existing
octet-stream protocol and X-Upload-Metadata containing filename, size,
sha256, version and request_id. Return {id}. Limit to 16 MiB per file and
128 MiB active bytes per space, including copies. GET S/files/{file_id}
returns one metadata row. GET S/files/{file_id}/content uses the same
verified attachment response as distribution. Managers withdraw with
POST S/files/{file_id}/withdraw {version}, returning {ok:true}. Keep
metadata and receipts. Withdrawn content returns 410 file_removed.

GET S/branches, GET S/tree?ref=BRANCH&path=PATH and GET S/blob with
the same fields use ordinary browse shapes, including empty root path.
GET S/pulls returns {items} of pull summaries newest first. POST S/pulls
accepts version, base, head, base_oid, head_oid, title and body. Return
{number}. Compare distinct private branches, using normal review text
limits. GET S/pulls/{number} returns the detail example. Return current
tips, changed filenames and bounded plain unified diff text from the
merge base. Show unavailable comparison with null tips, empty files and
null patch if unresolved. Never silently truncate. Comments and reviews
are oldest first. Actions use POST S/pulls/{number}/actions with version,
generation, base_oid, head_oid, action and body. Use comment, approve,
request_changes, close, reopen or merge. Require a nonblank comment or
request for changes. Use empty body for lifecycle actions. Return
{ok:true}. Reviewer or higher can comment and review, nobody reviews
their own PR. Author with contributor access or manager can close/reopen.
Owner or manager can merge a clean current comparison. Block outstanding
current requests for changes and any active publishing rule on the
destination. A merge never publishes. Reopening advances generation.
Reviews apply only to matching generation and both exact tips.

POST S/tokens is session-only, same confirmation, issuance UUID and
lost-secret handling as package tokens. Send password, issuance_id,
scope (read or write) and version. Return own credential row plus token,
a one-time spc_ followed by 43 URL-safe characters. POST
S/tokens/{token_id}/revoke {version} returns {ok:true} for one's own
token. Check write consent against the visible audience and all active
rules at issuance. Change version on audience or policy changes and
invalidate stale write consent. Keep reads working while consent is stale. Preview and
confirm consent for a selected write token, showing all matching rules
and people. Update version in place. Permanent revocation or downgrade
requires new issuance. Management uses session+CSRF or an unrestricted
account token with final revalidation. No password outside issuance.
Never send private Git credentials to an API path.

Use /git/spaces/{id}/{name}.git as the only private Git remote, where
id identifies the parent and name is the opaque space ID. Use Basic
authentication with account username and dedicated token. Offer plain
Git setup with git clone -c credential.useHttpPath=true. Verify the
canonical origin and path before passing a credential. GET S/status
returns the last 50 accepted updates with newest first. It has no query
parameters. The CLI filters that window locally for --branch. GET S/audit
returns the 50 latest private management and publication events, newest
first, to managers only. Status and audit fields follow the examples.

## Storage and delivery

Migration 0014 adds dedicated records, protects all existing data, and
refuses unsafe reversal. Use the project lock for public writes and the space lock
alone for private receives. Follow the design's transition and disclosure
lock order. Never take a project lock from inside a space lock. Apply the [journal](private-spaces.md#durable-result-and-recovery)
and SQL constraints there. Guard immutable inputs against replacement,
ensure every file, PR and review relationship stays in one space, and
keep monotonic versions, nonreusable credentials and one delivery per
accepted sequence and rule. Use the existing Git timeout and 64 MiB pack
limit. Bound inspection to 256 new commits, 50,000 entries per tree and
an aggregate deadline. Refuse unsupported histories before admission.
Keep ordinary Private and Public requests on their existing path.

Use one active rule per private branch, matching paths at activation,
one existing public base, and a stable generated public review branch.
Permit private-only edits and linear fast-forward pushes to an active
source by named writers. Hold a cross-boundary removal and edit even if
the paths have different names. Use the net diff only for that move check. A draft added
and deleted inside the push is absent from both tips and cannot trigger
a hold. An earlier accepted private-only deletion cannot hold a later edit. The fixed HTTP experiment tests
transport only. Use a separate hold case in production acceptance. Give
the generated commit and PR a neutral public title and server identity.
The authorizing publisher sponsors the PR. Never copy private messages.
Keep private work usable on a hold. Attempt delivery automatically on
receive after recording private acceptance. Bound work and leave durable
pending work for reconciliation when interrupted. Status values are
private, unchanged, pending, held, authorized, installed, published or
recovery_required. authorized and installed both warn that disclosure
may already have happened. Record the latest outcome for each receive.
Only published includes a public PR number. A fresh matching baseline
and confirmation are mandatory after a hold. Reject unrelated routes
that could introduce history into a Hybrid store without admission.

Standard setup enables Hybrid storage automatically. Only a
[development database stored at the top level](../DEVELOPMENT.md#convert-a-development-database)
needs `manage.py enable_hybrid` offline from `backend/` after backup and
migration. Use `manage.py reconcile_spaces REPO_ID` to
finish interrupted work and `manage.py disarm_spaces` offline after
restoring. All three commands are idempotent. Reconciliation finishes
authorized disclosures first, recovers public merges, then checks pending
exports against the resulting public state. It processes up to 100 exports
per invocation. Repeat if the command reports outstanding work.
Before conversion, a top-level database supports ordinary modes and
returns 409 hybrid_disabled on Hybrid setup. Reserve the top-level
`platform.sqlite3` path as a directory on setup and conversion.
No server flag may change a destination or bypass access checks.

## Clients

The browser offers **Private**, **Hybrid** and **Public** during creation
and in Access settings. Use **Spaces** in a Hybrid project. Use /repos/{id}/spaces for the list and /repos/{id}/spaces/{name}
for its Files view. Show the
space name, lock, audience, publication scope and current role, including
on phones. Keep the four destinations from the design. Offer creation
from the file and PR workflows. Display credentials only in the one-time
browser response with copy fallback and loss recovery. Use the project's
normal session checks, private handling of errors, disabled stale actions,
and keyboard and focus conventions. Tokens and private content stay out
of URLs, clipboard by default, storage and diagnostics. Never prefetch
private contents. Use plain text for uploaded names, reviews and patches.

The CLI extends gp. Keep global --json, --account and explicit retry
rules. JSON successes print the exact API response. Use existing exit
codes, verified file transfers, local bindings, host identity and Git
isolation. Include a usable browser link for issuing a Git credential.
Read the private Git token only from GIT_PLATFORM_SPACE_TOKEN in gp,
separate from the ordinary API account. Never save or print it. Plain
Git can also use the dedicated remote with its own path-aware helper.
A branch preview before pushing is local and advisory. Show changed
paths against the verified remote tip, complete selected changes,
current policy and audience. Require an explicit destination on mismatch.

```text
gp repo create NAME [--mode private|hybrid|public]
gp repo mode ID
gp space list ID
gp space show ID SPACE
gp space plan ID ACTION [--space SPACE] --input FILE
gp space confirm ID --plan PLAN --sha256 DIGEST
gp space create ID --name NAME [--base BRANCH]
gp space invite preview ID SPACE (--team TEAM|--user USER) --role ROLE
gp space invite confirm ID SPACE --plan PLAN --sha256 DIGEST
gp space access ID SPACE
gp space consent ID SPACE --token-id TOKEN_ID
gp space clone ID SPACE DIRECTORY
gp space branches ID SPACE
gp space tree ID SPACE --ref BRANCH [--path PATH]
gp space blob ID SPACE --ref BRANCH --path PATH
gp space preview ID SPACE --branch BRANCH
gp space push ID SPACE --branch BRANCH
gp space status ID SPACE [--branch BRANCH]
gp space audit ID SPACE
gp space files ID SPACE
gp space upload ID SPACE FILE --version N [--sha256 SHA256]
gp space download ID SPACE FILE_ID --output FILE
gp space withdraw ID SPACE FILE_ID --version N
gp space rule preview ID SPACE --branch BRANCH --base BASE --path PATH --pusher USER [--additions] [--deletions]
gp space rule confirm ID SPACE --plan PLAN --sha256 DIGEST
gp space rule pause ID SPACE RULE_ID
gp space pr list ID SPACE
gp space pr show ID SPACE NUMBER
gp space pr create ID SPACE --version N --base BASE --head HEAD --base-oid OID --head-oid OID --title TITLE [--body TEXT]
gp space pr ACTION ID SPACE NUMBER --version N --generation N --base-oid OID --head-oid OID [--body TEXT]
```

Use request-changes for request_changes in the CLI. --path and --pusher
repeat on rule preview. Generic plan accepts all management actions,
including copy and mode. Use bounded JSON input and allow - for stdin.
Create space, consent and pause rule shortcuts return a preview for explicit
confirmation. All confirm spellings send the same plan and digest. Only
the project ID and plan are needed to route a confirmation. For space
aliases also bind the selected space and action by checking a prior
GET R/space-plans/{name} (name is the opaque plan ID, same preview
response, actor only). Accept --request-id on writes with receipts,
requiring the original SHA-256 on upload retry. Surface version changes
before a retry and never auto-reconfirm. For explicit repository creation
use the new endpoint. Keep private creation without --mode unchanged.
