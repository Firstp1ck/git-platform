# Working across accounts and checkouts

A developer can keep a work account and a personal account on one
machine. They need to know who will push, where a link goes and which
commit will be checked out. A script needs to discover the same routes
and limits and distinguish an empty response from a failed read.

This proposal extends the [CLI](../cli/README.md) and the
[identity contract](identity.md) on Linux. It preserves normal commands
when no account has been configured. Git and browser sessions remain
independent of the CLI. No new database tables are needed.

## Picking an account

Keep only selectors, canonical origins, expected usernames and checkout
bindings in the user's private configuration. A named account uses
GIT_PLATFORM_TOKEN_NAME, replacing NAME with the exact selector, matching
[A-Z][A-Z0-9_]{0,31}. Usernames keep the host's lowercase slug rules.
Use the same HTTPS or loopback origin rules as existing commands.

```text
gp account add WORK --user alice --origin https://git.example.org
gp account list
gp account bind WORK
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
  versioned document atomically under a per-user lock. Enforce ownership,
  0700 directory and 0600 regular file, no symlinks and 256 KiB maximum.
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
For PR checkout resolve the current PR and head tip, fetch the exact
branch, compare the fetched commit and recheck the branch. Publish a new
detached checkout at that commit only on agreement. A deleted or moved
source must leave the destination absent. Do not update a user's branch.

On push require the current symbolic branch, the confirmed full 40-digit
lowercase commit ID and a local origin that resolves to this repository
on the same host. Verify the effective server permission. Require exactly
one ordinary fetch URL, with no distinct push target. Use the canonical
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
as complete. Include a usable resume cursor in bounded diagnostics.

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
on complete success. Treat a malformed success or unsupported older host
as an explicit failure. Make credential checks and fallback behavior
visible. Preserve existing command exit codes and human output.
