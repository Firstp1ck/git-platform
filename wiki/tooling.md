# Working across accounts and checkouts

A developer can keep a work account and a personal account on one
machine. They need to know who will push, where a link goes and which
commit will be checked out. A script needs to discover the same routes
and limits and distinguish an empty response from a failed read.

The [CLI](../cli/README.md) extends the [identity contract](identity.md)
on Linux. Existing commands still work without a named account. Git and
browser sessions remain independent of the CLI.

## Picking an account

Keep only selectors, canonical origins, expected usernames and checkout
bindings in the user's private configuration. A named account uses
GIT_PLATFORM_TOKEN_NAME, replacing NAME with the exact selector, matching
[A-Z][A-Z0-9_]{0,31}. Usernames keep the host's lowercase slug rules.
Use the same HTTPS or loopback origin rules as existing commands.

```text
gp account add WORK --user alice --origin https://git.example.org
gp account list
gp account bind WORK [--replace]
gp account unbind
gp account remove WORK
gp --account WORK auth status
gp doctor [REPO]
```

- Add validates the server identity before saving a profile. Require an
  ordinary token, including a repository token. Never save or display a
  token. Add refuses duplicate names. Remove refuses a bound name.
  Bind and unbind operate on the canonical root of the current worktree.
  Use the nearest root and treat linked worktrees independently. Confirm
  replacement with an explicit --replace. Never infer the user from
  author metadata, remote usernames, checked-in files or Git helpers.
- Select an explicit global --account first, then an exact worktree
  binding, then the existing environment. Require an exact normalized
  origin match if either URL environment variable accompanies a selection.
  Keep rejecting both URL variables together. If a profile, token or
  expected username is missing or wrong, stop before any repository
  request. Do not fall through to a different credential. Anonymous mode
  may use a selected origin but must suppress every credential and skip
  the identity request. Preserve dedicated dispatch and package credentials
  through the existing unbound environment.
- Use a private file at ~/.config/git-platform/accounts.json. Write a
  versioned document atomically under a per-user lock. Require a 0700
  git-platform directory and a 0600 regular file of at most 256 KiB.
  Check caller ownership and reject symlinks at each of HOME, .config,
  git-platform and accounts.json. HOME and .config may be 0755 but
  must have no group or other write bits. Never change their permissions.
  Never silently replace an unrecognized or damaged file. Avoid accessing
  this file in help and version output. Make listing and removal usable
  offline with no credentials. A missing configuration must never create
  files on an ordinary read.
- Add GET /api/v1/account/identity for ordinary bearer credentials. Return
  {user,scope,repo_id}. Use account with null repo_id or read or
  write with an integer repo_id. Revalidate before returning it. No secret,
  installation path, other memberships, token digest or session ID. Return
  401 invalid_credentials for invalid explicit authentication. A signed-in
  browser cannot prove which credential the terminal holds.
- Auth status identifies the selector, whether it came from a flag, a
  binding or the environment, the trusted origin and the verified identity.
  Doctor adds repository resolution, effective capabilities, installed Git
  availability and a separate authenticated upload-pack discovery check.
  Report missing Git, failed authentication, inaccessible repositories,
  failed transport and stale aliases distinctly. Never push to diagnose
  access. A public clone by itself says nothing about authentication.
  Do not run credential helpers or reveal their configured arguments.

## Git shortcuts

```text
gp repo clone REPO DIRECTORY
gp pr checkout REPO NUMBER DIRECTORY
gp repo push REPO --branch NAME --oid OID
gp browse REPO [--pr NUMBER [--tab TAB] [--thread ID]]
gp browse REPO --ref BRANCH [--path FILE [--line LINE]]
```

REPO is a positive repository ID or owner/name. Resolve aliases through
the API. Bind the action to the repository ID. Accept the canonical
clone URL only when it exactly matches the trusted origin, returned owner
and name and expected /git/OWNER/NAME.git path. Never pass a raw remote
URL, repository-supplied option, SSH or file transport to Git. Do not
prompt, open a browser, modify an unrelated checkout, or install helpers.

Clone into a new directory. Refuse an existing destination, even if empty.
Stage beside the destination in a private random directory and publish
with no replacement. Clean up only this command's unpublished copy. Leave
the canonical origin free of credentials. Check out main if present.
Retain an unborn main when absent and explain how to select a branch.
For ordinary PR checkout resolve the current PR and head tip, fetch the exact
branch, compare the fetched commit and recheck the branch. Publish a new
detached checkout at that commit only on agreement. A deleted or moved
source must leave the destination absent. Do not update a user's branch.
For [fork PRs](community.md#cli), fetch and verify the published snapshot
from the target. A later push to the contributor's fork is independent.

On push require the current symbolic branch, the confirmed full 40-digit
lowercase commit ID and a local origin that resolves to this repository
on the same host. Verify the effective server permission. Require exactly
one ordinary fetch URL and no pushurl. Use the canonical
server URL for the transfer. A stale local branch, an untrusted remote,
an unavailable object or an unverified identity stops the operation.
Name the user, destination, branch and captured commit on stderr before
transmission. Push only that commit to refs/heads/NAME without force,
tag following, hooks, recursion or automatic retry. Never modify local
tracking refs or stored remotes. Verify the remote tip separately.
Keep an acknowledgment distinct from an uncertain transmission or a
subsequent failed verification. Offer a new PR link only for a verified
topic branch with a possible target.

Run Git in a separate process group with an explicit executable, a clean
environment and bounded I/O. Local inspection never receives account
credentials. Use a fresh, empty bare sender with read-only access to the
source object database for a push. Use only the confirmed SHA as the
source. No repository configuration in the authenticated process.
Use an isolated home, empty template, no global or system configuration,
no credential helpers, no URL rewriting, no proxy, no redirects and no
external filters. Disable hooks and prompts. Restrict transport to the
selected scheme and verify HTTPS with the same trust roots as the CLI.
Use a process-local Basic header for Git, never in argv, a URL, a local
file or logs. Sanitize diagnostics, including child errors and progress.
Terminate the process group on cancellation, timeout or oversized output
and wait for it before cleaning up. Do not weaken Git durability settings.

## Browser return

Print a URL using the trusted origin and canonical numeric repository
route. For PRs validate the tab and thread and keep thread in Discussion.
For a file, preserve ref, path, view=blob, tip oid and an optional
one-based line. Use URL encoding for spaces, Unicode and separators.
Check the existing path and revision rules. Never encode credentials,
file contents or an account binding into the link. On login keep the
complete internal return path. If the tip has changed, explain it and
suppress stale highlighting. Keep a visible copyable fallback for Git and
CLI commands when the clipboard is unavailable.

Use the existing new-PR ref parameter after a verified push. Show the
chosen branch and handle a branch that has disappeared without silently
substituting another one. A PR checkout example must name its host and
repository and keep authorization local to the developer. State that a
terminal and browser may use different accounts.

## API access from scripts

A script should be able to request a small slice of a list and ask the
host which operations, limits and retry rules it supports. Provide an
anonymous GET /api/v1/schema with a versioned JSON catalog. Include
routes, methods, authentication, query and body field names, response
envelope, paging, field selection, size limits and replay behavior.
Use route templates only. Never include configured origins, account
names, enabled services or example secrets. Check route coverage against
the registered API patterns. Keep the catalog in the backend package
so installed hosts do not depend on a developer checkout.

Add optional server-side projections to GET /repos, /repos/{id}/issues
and /repos/{id}/pulls. With no new parameters, keep the old shape,
ordering and limits. With any of limit, before or fields, return
{items,next} sorted by decreasing ID (repository) or number (local issue
or PR). Apply access restrictions before selecting a page. The exclusive
before value must be positive, with at most 18 digits. Limit defaults to
25 and accepts 1–25. Next is the last returned key when more results
exist, otherwise null. Return next even if the row projection omits the
key. Use a comma-separated set of existing top-level fields. Reject
empty, duplicated and unknown fields and parameters with 400 invalid_input.
Avoid loading unrequested large text. Never allow a projection to
include additional database columns. Do not promise a snapshot across
requests. The next page always checks current access.

```text
gp schema
gp api /repos --fields id,name --paginate
gp api /repos/7/issues --query limit=10 --query before=30
gp api /repos/7/issues --method POST --input issue.json --request-id UUID
```

Require one relative API path with a single leading slash, prefixed by
the client with /api/v1. Accept only static path segments, canonical
IDs and slugs. Reject authorities, schemes, traversal, encoded separators,
backslashes, control characters, embedded query strings and fragments.
Allow separate repeated --query KEY=VALUE arguments with distinct keys.
Encode once. No arbitrary headers or origin overrides. GET is the default.
Use --fields and --paginate only for compatible routes. Keep existing
cursor formats for older paged collections. Fetch serially, preserving
filters and selected fields. Require cursor progress. Cap aggregation at
100 pages, 8 MiB total and 120 seconds. Never report a partial collection
as complete. Identify the starting cursor in bounded diagnostics so
a restart includes discarded rows.

POST requires a catalogued ordinary-token JSON write, a bounded JSON
object from a regular file or stdin and explicit request ID when used
by the endpoint. Preserve the existing command for uploading, running a
workflow, preparing advice and managing credentials. Do not accept
passwords, browser sessions, raw binary or token management through the
generic client. Never retry a mutation automatically. Show an uncertain
outcome with the same operation and request ID, keeping body and secrets
out of diagnostics. Preserve response status, API error code and a
validated Retry-After value on throttling. Describe the affected limit,
what can safely be repeated and when to narrow the request.

The CLI prints JSON for schema and general API calls. A single page
returns the original JSON. Aggregated reads return {items,next:null} only
on complete success. Report a malformed success response or a missing
server capability as an explicit failure. Make credential checks and
fallback behavior visible. Preserve existing command exit codes and human output.

## Catalog format and script compatibility

The [examples](fixtures/tooling.json) fix the JSON field names.
schema_example is an excerpt. The real response includes one operation
per method and expanded path, ordered by path then method. Represent
dynamic repository IDs as {id}, local numbers as {number}, other IDs
with their route name (such as {thread_id}), and slugs as {user},
{owner} or {name}. Match `{id}`, `{number}` and every `{*_id}` as a
canonical positive decimal of up to 18 digits. This includes token IDs.
Match the three slug placeholders with `[a-z0-9][a-z0-9_-]{0,63}`.
For each method check whether any concrete path matches two templates.
For example, a slug can match a decimal ID, but an ID cannot match
the literal segment validate. Expand alternatives and optional suffixes into
separate entries, including both attachment roots, metadata and content.
Exclude the web app and Git smart HTTP. Test both directions against the
Django routes and valid methods, including the action-dependent session
handler. The endpoint requires no credentials, query or body. Reject an
invalid explicit credential even on an anonymous read.

- Version 1 declares /api/v1 as base. Limits cover the default JSON
  request, binary upload, Git input and unpaged list ceilings. Keep
  narrower per-operation bounds in the linked workflow contracts.
- Access is the minimum ordinary authority for this operation. Use public
  for open reads, read for a readable repository, member for signed-in
  membership lists or member-only details, collaborate, push and owner
  for those capabilities on reads and writes, account for unrestricted
  account actions, bearer for token identity, session for browser operations and
  recovery for anonymous login and recovery. Actual repository grants,
  token ceilings and action-specific validations always apply. For example,
  advice preview needs collaborate, shared advice needs member to read,
  administrative settings need owner, and star and profile edits need
  account. The [community](community.md#participation) participant descriptor
  permits signed-in accounts within credential scope. Discussion writes
  additionally require current posting rights. The collaborator requirement
  for PR comments and threads allows a narrow exception for a published fork
  PR's own author. Check these against handlers as well as decorator flags.
- Query, body and fields are sorted distinct arrays. Include optional
  keys in query and body. The five binary uploads have body `["$bytes"]`,
  replay receipt and client false. Their request_id is part of
  X-Upload-Metadata. Response is object, items for an invariant collection
  with an items key, or bytes. Use object and null paging for the
  merge-policy read since a branch query returns a single object.
  A non-null paging descriptor states the
  cursor parameter, ascending, descending or ranked order, maximum row count
  and whether paging requires an explicit query. Describe paging even
  if the generic client cannot combine that route. For example, grants
  use ascending after. Only /search/code uses ranked with cursor before
  and max 5. The scan moves toward smaller IDs and each page ranks
  originals before forks. Fields is empty
  except on the three projected collections. Return exactly the selected
  keys on each row, including null and false values.
- Replay is none, receipt, pull, comment or issuance. Mark the ordinary
  account receipt for dual-purpose dispatch. Dedicated dispatch tokens
  have their own receipt namespace. An issuance identifier identifies
  a lost result and can never disclose a secret twice.
- Client is a boolean. Mark false for browser authentication and
  recovery, credential management, byte transfers, workflow dispatch
  and control, advice preview and sharing, delivery retries and private space operations. These
  actions use their existing confirmations and dedicated clients. A
  general request never supplies credentials other than the selected
  ordinary token. Local restrictions still apply if a malformed catalog
  claims a sensitive operation is available.

Fetch and validate the catalog once per generic invocation. Both
`gp schema` (also with --anonymous) and `gp --anonymous api /schema` make one unauthenticated
GET, including with a named origin. For `gp api /schema`, perform the
usual identity check first if a named account applies, then make one
authenticated catalog GET. Return that catalog directly.
Reject unknown versions, duplicate method/path pairs, overlapping
templates and malformed required fields. A version change is required
when an existing meaning changes. New operations and optional attributes
can be added within version 1. Clients ignore extra top-level and
operation keys for validation and preserve the original schema output.
An unfamiliar access, replay, response or paging value disables only
that operation in the generic client. Refuse it before the target
request. Missing required keys and wrong types still fail the catalog.
Test an extra attribute and a future descriptor next to a known read.
Report a missing route as an unsupported operation. Keep commands that
work without the catalog available. Never treat a path template as a URL.

For every allowed generic POST (replay receipt, pull or comment)
require --request-id, insert its canonical
UUID into a copy of the body and reject a request_id in the input file.
Refuse the flag for an operation without a receipt. Require a UTF-8 JSON
object with distinct keys, using the ordinary body limit both before and
after encoding. Check parameters against the catalog and preserve the
server's validation errors. Use the existing exit codes. When present,
include Retry-After as retry_after in JSON diagnostics only for an
unsigned decimal value of 1 to 86,400 seconds. Never sleep or resubmit.

Automatic pagination requires response items, order descending, cursor
before and an envelope with exactly items and next. Require a positive
integer cursor when next is non-null. Reject --paginate on ranked
search even when its first page contains no forks. Preserve every query
except the cursor. For opt-in collections send limit=25 when the user
omits it. Require a nonempty page for any non-null next. Reject a cursor
that fails to decrease, extra envelope fields and inconsistent projected
keys. Buffer until success. On failure discard the aggregate and identify
the original starting cursor for a complete restart. A later cursor on
its own would skip the discarded items. Other paged operations, including
ranked search and grants with additional response fields, remain usable
one page at a time through their dedicated commands or a single GET.

## Account and checkout results

Identity accepts only ordinary account or repository bearer tokens.
Use 401 auth_required without authentication, 403 forbidden for a
browser session and 401 invalid_credentials for an invalid explicit
credential. A scoped token retains the recorded repository ID even
after grant loss. Identity proves who holds the credential. Every
repository request independently checks whether it still works there.

Keep the account file and list output distinct as in the examples.
Order accounts by selector and bindings by canonical absolute path.
Return {ok:true} for account edits. Bind reads the local account name
and root only. Do not change a binding on an ordinary command or clone.
An existing identical binding is a no-op. Unbind accepts no selector
and is idempotent. Allow removing a stale path from outside a deleted
worktree with `gp account unbind --path ABSOLUTE_ROOT`. Require the
exact saved path, with no filesystem lookup or recursive prefix match.
Never use a saved path to delete a checkout. Use a three-second lock
deadline and recheck the current document under lock before replacing it.
After a successful replacement sync the containing directory.

Use name null for the environment. The other status sources are flag
and binding. A successful doctor result includes {status,git,repo,alias,
upload_pack}. Status is the same as auth status. Git is the installed
version string. With no repository argument return null for the final
three fields. With an argument, require the current Repo, a boolean
alias indicator and upload_pack true following a valid authenticated
advertisement. Print the canonical name on an alias. On failure return
a nonzero exit with the failed check and a safe next action. Include
no secret, raw Git error or arbitrary response bytes.

Return absolute destination paths for clone and checkout. An unborn
checkout has branch main and null oid. Detached PR checkouts have null
branch. Push returns the verified remote oid, branch, numeric repository
id and a new_pull URL or null. Browse returns {url}. Support --anonymous
for browse, clone and PR checkout on readable public repositories.
Use no account checks or authentication header for those reads. A push,
auth status or doctor always requires a verified token. These Git
shortcuts use the selected account and a 120-second total deadline,
including post-transfer verification. Capture at most 1 MiB each of
Git diagnostics and machine output. Transfer packs directly through
Git within the host's existing limits. A lost push response, a partial
update or an inability to verify is an error. Give the user the branch
and oid to verify before attempting another push.

## Resolving the account before a request

Account administration takes its selector as a positional argument.
Reject global --account and --anonymous on these commands. Add uses
only its explicit --origin and the named token. This lets somebody
configure a second host without changing a working shell. Bind requires
an existing selector and a worktree. Binding replacement uses
`gp account bind WORK --replace`. Listing, binding, unbinding and removal
are local operations. A binding to a deleted checkout remains
removable by absolute path. Validate the entire document before any
edit, including that each selector names a saved account. Reject concurrent changes instead of
overwriting a newer document.

When a saved binding might apply, resolve the real current directory
and nearest worktree root. Ignore Git directory overrides in the
environment. An inner checkout cannot inherit an enclosing binding.
An unreadable or damaged applicable binding is a configuration error.
Do not require Git just to use an environment token with no bindings.
Show the selected source in status. A checkout binding controls gp
commands only. Cloning, PR checkout and browser sign-in never persist a
new binding. Do not infer a binding from a matching repository name.

For an authenticated command with a named account, validate the origin
and local arguments first.
Check the expected username with one authenticated identity request
before any other host operation, including original CLI commands.
A changed account gets exit 2 with account_mismatch. Never print the
unexpected username or fall back to the environment. A direct identity
read reuses that result. If the server lacks the identity endpoint, stop
with the ordinary 404 not_found and explain named accounts require a
newer host. Existing unbound commands keep working. For a confirmed
review share check --origin before this request. Anonymous operations
skip identity and all token handling. Account selection must never
change the caller's environment.

When preview uses a named account, include `--account NAME` before
`advice` in both printed run and share commands, even if a worktree
binding selected it. Keep the absolute interpreter and script paths,
the origin prefix, actor and confirmation digest from the existing
[review flow](review-agents.md#cli-flow). A missing or changed profile
must stop the command before sending any token to a different host.
Keep the existing environment commands when no account was selected.
Name the original selector and token variable in retry guidance and
actor_changed errors for named writes. Test
both commands outside the bound worktree with a different default
credential and verify which credential the original host received.

Use exit 2 usage for bad local arguments, unsafe files or origins and
unknown selectors. Bad credentials and other host errors retain status,
code and exit 1. Malformed successes, timeouts, local I/O failures and
failed Git transport use exit 3. Preserve exit 130 on interruption.
Reject a changed push source locally with exit 2. Once transmission
might have started, distinguish a confirmed Git rejection from an
unknown outcome. Use exit 3 with push_rejected or push_unverified
respectively, even if a different writer moved the tip after a successful
push. Do not print a success link in either case.

## Verifying the Git destination

Check the scheme, host, effective port and canonical path of each Git
URL independently of general Repo parsing. For loopback, accept an
omitted HTTP port only on the configured port 80. Reject a different
explicit port before any Git request. Apply this to doctor, clone, PR
checkout and push, including a saved origin using an old repository name.

Doctor and Git shortcuts with authentication check identity even for
an environment token. Use the verified username with the selected token
for Git Basic authentication. For doctor, check the selected remote's
upload-pack advertisement over the canonical smart HTTP URL. Require
HTTP 200, the upload-pack advertisement content type, the service
packet, its flush and a valid bounded ref advertisement. Handle an
empty repository. Report the Git version and the result of this probe.
This checks gp's own credential. A developer's separate Git helper may
still select another account. The alias flag in doctor describes the
REPO argument, independent of the current directory's remotes.

For push read the local origin without applying URL rewrites or following
configuration includes. Require one credential-free URL matching the
selected origin and /git/OWNER/NAME.git exactly. Reject a pushurl, even
if equal, and multiple URLs. Resolve its owner/name independently and
compare repository IDs. A permanent alias resolving to the same ID
is safe. Show the old and canonical names to the user. Require the
requested branch and oid to match HEAD before starting the transfer.
After Git returns success, read the exact remote branch again through
the authenticated API and compare the oid. Return a new PR link if the
branch differs from main and main exists. A matching tip alone cannot
prove an unacknowledged push succeeded.
Treat a porcelain rejection for the requested branch as push_rejected.
If Git acknowledged the push but verification failed, say so explicitly
in push_unverified. Once the requested commit is verified, failure to
check main affects only the optional link. Return success with new_pull
null and warn on stderr if the check failed unexpectedly.

For same-repository PR checkout the relevant tip is the current head branch.
Read the pull and resolve that branch by name, fetch it into a clean
repository, then verify the exact branch and repository identity again.
This works even if the base was deleted. Never run code or recursively
initialize submodules in fetched content. Clone and checkout must
leave a usable origin and ordinary Git object database independent of
temporary files. No tokens or provider variables may reach checkout
steps, credential helpers or Git config.

## Link and scripting examples

The plain browse command returns /repos/{id}. For a pull request use
/pulls/{number} below that root. Accept files, discussion or merge for
--tab. A thread sets discussion when omitted and rejects a conflicting
tab. Confirm the thread belongs to the requested pull. With --ref alone
return the branch root. For --path require a file at that branch and
include the blob's own oid field, which identifies the observed commit.
A line requires a text preview and an existing line. Count from one and
split on LF only and ignore a trailing empty part after the last LF.
A URL carrying an
oid must indicate a changed revision even without a line or search query.
No link implies continuing authorization.

Offer copyable clone and PR checkout commands on Code and PR pages.
Use the [review command origin rules](review-agents.md#ui-and-compatibility)
and a safe suggested relative directory. Include --anonymous only for
a signed-out public read. Explain that the directory must be new and
the user should check `gp auth status` for a private checkout. Commands
use the numeric repository ID. Keep the ordinary Git clone URL available.

For scripts, `gp schema` reads the public catalog without a credential.
`gp api` uses normal authentication unless --anonymous is explicit.
Anonymous mode allows a single GET or compatible paginated GET on a
public or read operation. Accept --input - for bounded noninteractive
stdin. Reject --input on GET or --query, --fields and --paginate on POST.
Use --fields as shorthand for the fields query and reject both together.
Only accept canonical positive decimal cursors on the three new lists.
Invalid or repeated supplied values get 400 invalid_input at the host,
including a limit above 25. No silent clamping.

For this catalog version, both the backend and the CLI use the
[generic_writes list](fixtures/tooling.json) for general POST access.
It covers discussions, issues, PR creation, projects, profile, stars
and inbox changes. These all need a request ID. For every other POST
keep client false. For GET, set client false for exactly the paths
listed under `generic_read_exclusions` in the same fixture. Apply those exclusions
locally to concrete paths even if a server advertises client true.
Shared advice history and file metadata are ordinary permission-checked
reads. Use dedicated clients for advice preview, session data, credential
lists, space operations and binary downloads, including Actions artifacts.
Never use the server's description to bypass local restrictions. Preserve the
payload as data. A malformed or oversize generic response fails the
whole operation with exit 3.

The tests use the fixture as an independent expectation. Ship no runtime
dependency on the checkout's `wiki/` directory. For unsupported operations
and bad command syntax return exit 2 before the target request. If the
server lacks the schema route, return its 404 and a compatibility hint.
Catalog reads do not count toward the 100 data pages. Preserve plain
single-page results up to 8 MiB and terminal-safe JSON even on a TTY.
If a pull list exceeds that budget, suggest --fields or a smaller page.
For a large individual pull suggest `gp pr show`. At the aggregate
limit, explain how to page manually from the original start with
`--query before=ID`, using each successful page's next value.
