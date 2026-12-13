# Finding repositories and contributing

A reader can follow a reviewer's name to their work, look up a symbol
in another repository, star it and fork it into their own account.
A maintainer can rename the original without breaking old remotes and
organize issues and reviews in a project. Keep Activity separate from Inbox.

The host adds discovery and contribution to the [identity model](identity.md).
The examples behind it are [developer
accounts 2, 4, 5 and 14](github-research/developer-perspectives.md) and
[discussions S05, S16, S21 and S22](github-research/github-praise-research.md).
A Git author string alone cannot prove an account made a contribution.

## Shared behavior

See the [example responses](fixtures/discovery.json). Examples are
independent responses. In regex_page, 12 and 10 have readable sources.
The guest and scoped examples show different credentials. In the project
examples, move the issue to active, move it again to done and replay the
first request. The original acknowledgement leaves it in done.
Keep the existing API prefix, Repo shape, ID routes, receipt checks, CLI
output and origin restrictions. R means /repos/{id}. Check access before
looking up a resource and before sorting, counting or paging. Readable
means current public or member access intersected with credential scope.
Exclude pending repositories. Never return a hidden source's name, ID or
activity in a child, search, profile, counter or autocomplete.

An unrestricted account means a session or an account token. Scoped
credentials keep the membership and capability checks in access.py.
Guests may use public GETs on profiles, projects, social metadata, code
search and name resolution. Require membership to list stargazers,
including through a scoped token. A guest gets 401 auth_required. A
signed-in visitor gets 403 forbidden on a public member-only route.
For hidden repositories keep 404 repository_not_found for signed-in
callers. Never turn invalid credentials into an anonymous read.

Unless stated otherwise, paged lists use {items,next}, 50 entries and an
optional exclusive before ID, newest first, as in the inbox. Every new
POST accepts a request_id UUID alongside its named string fields. Return
200 and {ok:true} unless otherwise specified. Check current permission
before replay. Repeated writes keep their original result even when a
newer action has changed the current value. Refetch current state after
a write. Use the existing limits and errors for invalid input, denial,
conflict and overflow. Keep [account and repository operations](identity.md#account-and-repository-api)
compatible across clients.

## People, stars and discovery

- GET /explore keeps its public-only default. Optional q matches a literal
  substring of owner/name ignoring ASCII case. If supplied, require
  1–129 printable ASCII characters (0x20 through 0x7E), including at
  least one non-space. Preserve spaces and punctuation literally.
  Reject an invalid query with 400 invalid_input. Omit q to clear it.
  Optional kind is all (default), original or fork. Count a repository as
  a fork only when its source is readable. Use this rule for search
  ordering too. Filter before paging.
- GET /starred lists one's own currently readable stars, a page of Repo
  ordered by descending Repo ID. Require authentication. Scoped tokens
  see only their allowed repository. The [filtered Stars list](personal-discovery.md)
  uses /library/stars and defaults to the most recently starred project.
- GET R/social gives {stars,starred,source,can_star,can_fork}. Count unique
  stars. Starred is false for guests. Source is null or a readable Repo.
  A hidden original looks the same as an absent one. No public list of
  private stars. An unrestricted account can star any readable repository.
  Set can_star for that case. Set can_fork only for an unrestricted
  account when R itself is public. The visibility of R's own parent has
  no effect on this decision. A public fork can have a hidden parent.
  Scoped tokens can see the actor's existing star but can neither star
  nor fork. Use both server flags even for authenticated responses.
  POST R/star {state} takes starred or unstarred. Enforce one star per
  account and repo. GET R/stargazers returns a page of {id,user} in
  descending star ID to members only. Explain before starring that members
  can see the username. Removing a star removes that entry.
- GET /people/{user} returns {user,bio,repositories,contributions}. Count
  readable repositories owned by the account and visible contributions
  authored by that person as defined below. Show a profile to the
  account holder, or when the viewer can see an owned repository,
  a contribution or a [public pin](personal-discovery.md#pin-editor-and-profile-reads).
  For all other viewers and for unknown accounts return 404 not_found.
  A scoped credential gets no self exception outside its scope.
  A pin can make the biography public while both counts remain zero.
  Bio defaults to an empty string.
  POST /account/profile {bio} replaces one's public biography, at most
  500 code points, empty to clear. Require an unrestricted account and
  explain visibility before submission.
- GET /people/{user}/repos returns a page of readable owned Repo.
  GET /people/{user}/activity returns a page of that person's visible
  contributions. Apply the profile visibility rule to both.
- GET /activity requires authentication. Show contributions in current
  memberships and readable starred repositories. Never change inbox state.
  Filter both activity surfaces using current access. Use an immutable
  increasing activity ID, actor and foreign keys to actual authored rows.
  Record issue, issue_comment, pull, comment, thread and reply in the
  same transaction as the source, exactly once. Record this even when
  inbox.notify has no eligible recipient. Backfill the six source tables
  in ascending timestamp order. For equal timestamps use this kind order
  exactly, then ascending original ID within a kind. The order is issue,
  issue_comment, pull, comment, thread, reply. Use a unique
  foreign key for each source and require exactly one per activity.
  Never derive activity from inbox rows. No private audit,
  access requests, personal stars or credential events. Return each item
  as {id,actor,repo_id,owner,repo,kind,number,title,thread_id,created_at}
  using current names and the inbox link conventions. Thread ID is null
  except for a thread or reply. A title comes from the issue or PR.

## Names and independent forks

Keep the Git storage directory tied to the immutable repository ID.
GET /resolve/{owner}/{name} returns a current Repo for the canonical
slug or an alias, subject to current permissions. Support the web route
/r/{owner}/{name} via the same API. Redirect within the app to the stable
ID only after a successful lookup. Never redirect authenticated Git HTTP
requests. Resolve both discovery and RPC in place, including old names,
and apply the same permissions as the current URL.

POST R/rename {name} is owner-only and returns {ok:true}. Within one
transaction reserve the old slug indefinitely, update the canonical
name, and audit the change. Record action "Rename repository" and subject
"old -> new" using the two names alone (at most 132 characters).
Renaming to the current exact name is a no-op without an audit event.
Use a single namespace per owner across pending creations, forks, current
names and aliases. Reject collisions with 409 repo_exists, including a
return to a reserved name. Existing issue, thread, grant, notification
and retry links retain their IDs. Keep old operator references usable.
Aliases point straight to the immutable ID. Guard collisions in SQLite
in both directions. Move the canonical name and insert the old alias in
one immediate transaction. Keep the credential and current role in the
same Git admission query even when resolving aliases.

POST R/forks {name} requires a signed-in unrestricted account and a public
source. Return {id} for a new private repository in the caller's namespace.
For a visible private source return 403 forbidden. Do not let a private
repository be published via a server-side fork. A fork copies only
the Git branches and tags of the public source at clone time. No grants,
credentials, hooks, config, private refs, issues, SQL history or shared
object storage. Capture the complete refs/heads and refs/tags names and
OIDs once. Feed only their OIDs to git pack-objects --stdout --revs.
Bound the producer output to 67,108,864 bytes. In a new bare repository
run git index-pack --stdin --strict --max-input-size=67108864 on the
pack. Install the captured refs with git update-ref --stdin. Compare
the resulting names and OIDs with the capture and run git fsck --strict.
Support empty sources, with main as the unborn HEAD. Never check out code,
copy configuration, use hardlinks or write alternates.

Use the existing Git process supervisor and drain tracking for every
subprocess. Running these commands sequentially with bounded intermediate
storage avoids a live pipeline. If piped, register both processes and
terminate and reap both on failure, timeout or forced shutdown.

Reserve the target and request identity before copying. The ordinary
create endpoint must never resume a fork reservation. Stage the copy in
a private temporary directory, publish atomically on the same filesystem
and mark ready with provenance and the receipt only after success.
Serialize attempts for one reservation. On failure, retry the same UUID
without replacing a ready repository or serving a partial copy. Recheck
the credential and public source at completion. If access changed, leave
no visible copy. Name cleanup must never remove another attempt's data.
Test an interrupted copy and a retry after the directory was published.
A completed fork remains an independent copy when the source becomes
private, just like an earlier clone. Explain this when publishing. Hide
source links on access loss. Recheck access before returning a fork receipt.
Opening a [pull request from the copy](community.md#proposing-a-change)
requires a separate confirmation. The upstream receives the chosen
commit and its ancestry. Future pushes to the fork stay independent.

Use the existing receipt namespace. A pending fork reserves its UUID
across all receipt-backed writes by that actor. Reject changed payloads
or operations with 409 request_id_conflict. An ordinary creation or
different UUID using the reserved name gets 409 repo_exists. A completed
retry still needs an unrestricted account and a currently public source.
If the original is hidden, return the ordinary repository denial.

Wait at most three seconds for a per-target filesystem lock. Under that
lock, recheck reservations and completed receipts. Use main as the default
branch. Share a 10-second budget across copy and verification. A pack
over 64 MiB returns 413 limit_exceeded. Keep the pending reservation and
direct the user to cancel it on Account or with the CLI. Never suggest
an automatic retry for overflow. An interrupted copy, lock timeout or
incomplete verification returns 503 service_unavailable. Keep a failed
reservation private until retry or cancellation. Capture the source
visibility version before transfer and compare again under the final
write lock. Check authentication and current access first. Invalid
credentials get 401. A hidden source gets 404 repository_not_found,
and a readable private source gets 403 forbidden. If the source is
public again but its version changed, discard the copy and return
503 service_unavailable. Run Git outside the SQL transaction.
Inside it, recheck access, publish the directory, mark ready and record
provenance and receipt. After interruption, recopy only when a matching
pending reservation and server-owned staging identity establish ownership.
Fail closed on ambiguous directories. Keep completed targets untouched.

### Recovering a fork

Keep recovery independent of the browser draft. GET /account/forks lists
only the caller's pending reservations as a standard page of
{id,name,request_id,source}. The ID and name belong to the pending target.
The request ID is the original fork UUID. Source is a current public Repo,
or null with no source identifier, link or reason. Require an unrestricted
account for listing and cancelling. Keep pending repositories out of all
ordinary repository reads, Git routes and discovery results.

On Account, list the pending names and allow explicit retry only when
source is present. Retry POST /repos/{source.id}/forks with the original
name and request_id. Show the equivalent CLI command with --request-id.
If a lost response concerned a completed copy, the private target is
already in Repositories. Never persist the source or retry key in the
browser. A hidden source leaves cancellation available.

Errors after reservation, including 403, 404 and 413, leave the target
recoverable here. Do not release a name automatically on a client error.
Point users to Account or repo pending-forks even if their client dropped
the original UUID. Do not expose reservation details after access loss.

POST /account/forks/{id}/cancel takes {name,request_id}. Require the exact
target name and a new cancellation UUID. Use the same target lock as
publication. Revalidate the actor and check cancellation replay before
looking up the caller's pending target. Another owner's reservation, a
completed copy or a missing ID returns 404 not_found. A name mismatch
returns 400 invalid_input. A busy lock or uncertain directory ownership
returns 503 service_unavailable without releasing the name. Only remove
verified staging or unpublished data tied to this reservation. A crash
after cleanup must leave cancellation retryable. In one transaction release
the name, permanently retire the original UUID and save the cancellation
receipt {ok:true}. A late fork retry with a retired UUID gets 409
request_id_conflict after the usual permission check. Replaying the
cancellation must never affect a new repository with the same name.

### Upgrade and rollback

Take a stopped-server backup of the complete installation before upgrading.
Migration 0006 must refuse reversal before dropping any guard, column or
table when aliases, pending forks or completed fork provenance exist.
Without these guards, a build that lacks fork and alias support could
reassign an old remote or adopt an unpublished copy as an ordinary
repository. Protect biographies, stars and project boards from silent deletion.
Allow a clean reverse with only reconstructible backfilled activity.
Test that blocked reversal preserves the schema, guards and rows, and
that a clean reverse and reapplication succeeds. For rollback restore the
pre-upgrade backup offline, reconcile credentials and grants and verify
all remotes before serving requests. A backup omits subsequent changes.

## Project triage

GET R/projects returns {items:[{id,name}]} ordered by ID. POST R/projects
{name} returns {id}. Allow up to 100 per repository, names nonblank,
1–80 code points and unique within the repository. Use 409 project_exists
for a duplicate. GET R/projects/{id} returns {id,name,items}. Each item
is {kind,number,title,state,column} for kind issue or pull. Use the
current title and lifecycle state, with open for PRs until review states
land. Columns are triage, planned, active and done, in that order. Sort
within a column by kind and number.

POST R/projects/{id}/items {kind,number,column} adds or moves the item,
or removes it with column none. Require a writer for project changes.
Readers and visitors may view boards of readable repositories. Use
positive decimal numbers and real same-repository foreign keys. An issue
and PR with number 1 are distinct. Enforce one card per target per board,
up to 1,000 cards. Reject unknown projects and targets with 404 not_found.
Closing an issue leaves its project position alone. The board and issue
state answer different questions.

Apply the card cap only on insertion. Removing a missing card for a valid
target is a successful no-op. Protect card ownership on writes to both
the card and its targets. For the writer's picker, GET R/project-targets
requires can_push and kind=issue or kind=pull and returns {items} of
{kind,number,title,state}, newest number first. Use the current 1,000-item
limit. On overflow allow entry by number. Never load full discussion
bodies to populate the picker.

## Search across repositories

Keep literal branch search unchanged. GET /search/code takes q and mode
(literal, regex or symbol), optional repo (one decimal repository ID),
ref (only with repo), and before. Without repo search up to five readable
repos at a time in descending ID order. Use main, falling back to the
first branch in Git order. With repo, honor the explicit ref or use the
same default and disallow before. Hidden targets follow the ordinary
repository denial rules. Guests can search public code. Scope-filter
before paging. Response is {items,next}. Next is the last scanned repo ID
if more remain. Include scanned repos with zero matches so coverage is
visible. Order original repositories before forks within each page, keeping
descending IDs within each group. Explain page-local ranking in the UI.
For example, select IDs 13 through 9 in descending order with a sixth
visible result. Display originals 13, 11, 9 before forks 12 and 10.
Return next 9. Recheck the credential, readable window and provenance
after the scan. Rebuild current repository metadata. If the visible IDs
or lookahead changed, return 503 service_unavailable without stale hits
or cursor. With an explicit target, apply current access denial first.

Capture a monotonically increasing visibility version with each repository
in the initial authorized query, including for an explicit target. Start
existing repositories at zero and increment the version in the transaction
for every actual visibility change. A no-op or receipt replay leaves it
unchanged. Use the same version for fork publication. After Git finishes,
check the actor and current access first. Compare all scanned versions in
the same short transaction as the final authorization check. Any mismatch
invalidates the whole page with 503 service_unavailable, even when a
repository is public again and the branch tip matches its original value.
Return no excerpts, paths, OIDs or cursor on that error.

Each row is {repo,ref,oid,status,items}. Repo is a full Repo object.
Status ok uses the captured branch and OID and existing {path,line,text}
matches. Empty repositories use empty and null ref and oid. An explicitly
missing branch returns 404 ref_not_found. For a failed scan use too_large,
unsupported or unavailable, an empty items array and null ref and oid.
Never treat a failed scan as zero matches. Enforce the existing 200-line
and 512 KiB raw output caps per repository. Give regex validation, branch
resolution and all scans one 10-second monotonic budget. The CLI socket
waits 15 seconds and the browser waits 20. Mark unscanned rows unavailable
on deadline exhaustion. Use unsupported for non-UTF-8 paths or matching
lines. Use too_large for a count or byte overflow. Measure each complete
row, including its final Repo and hits, with the response JSON encoder.
Above 1,572,864 encoded bytes replace that row with too_large, preserving
its Repo and the page cursor. Keep other rows intact. Five rows plus the
page envelope fit the CLI's 8 MiB limit. Retain a final 413 limit_exceeded
guard on the serialized page. Never truncate a match.

Follow the existing q rules. Literal uses fixed text. Regex uses Git's
extended regular expression mode with no backreferences or counted
repetitions. Reject unsupported or invalid patterns with 400 invalid_input
even when no repos are visible. Validate against an empty file using
git grep --no-index -E. An exit code of 128 alone cannot distinguish a
syntax error from an operational failure. Check a bounded diagnostic or
run a known valid control in the same environment. A failure to run
validation returns 503. Never echo Git diagnostics or pattern text.
Allow an empty matched line, for example with ^$. Reject malformed ref
syntax with 400 invalid_input. Symbol requires a full match against
`[A-Za-z_][A-Za-z0-9_]{0,199}`. Reject other values, including names
containing $, with 400 invalid_input. Symbol returns whole-word
references and marks likely definitions with an
additional boolean definition on each symbol hit. Recognize at least
Python def, async def and class and JS/TS function and class declarations
with optional export. Describe these as text matches and explain the
limits of symbol resolution. No user pattern runs in the application
process or either client. Use bounded subprocesses and distinguish
malformed expressions from Git failures.

## Web and CLI

Use the existing Git Platform typography and colors. Keep Explore and
Inbox visible. On phones, group Activity, Starred, Account and Sign out
in an accessible disclosure. Show Code, Issues and Pull requests directly
and group Search, Projects and Settings under More. Identify the active
destination and retain keyboard focus when the menu closes. Keep actions
close to the repository name, wrap long names and confine horizontal
scrolling to code. Test at 320 and 375 pixels.

Add /activity and /starred for authenticated users, profiles at /people/{user}
from authors in issue and PR views, and an editable bio on Account. Put
public name filtering and a link to /search/code on Explore. Show current
star state, count, fork origin and Fork near the repository identity,
and Rename with a confirmation of the old and new name in Settings.
Expose /repos/{id}/stargazers to members. Offer copyable clone and upstream commands
without credentials. A renamed remote should lead to its canonical clone URL.
Never mutate a local checkout without an explicit command.

Use sibling links for profiles and their issue or PR. Show the biography,
repository and contribution counts and paged lists. Switch these lists
using ?tab=repos or ?tab=activity with separate before cursors. Load the
existing biography on Account before editing. Keep Activity free of Inbox
state controls. Explain who can see the user's name before starring.
Keep credential-specific error messages limited to login, recovery and
token routes. Account biography and fork operations use ordinary input
and request ID errors.
Preview the private fork target before submission. Fetch the new repo by
ID after success and display current clone and upstream commands. Explain
before confirmation that even the owner cannot rename back to a reserved
name. Explain that independent copies survive unpublishing.

Extend login return validation for every new route. Handle alias and
single-repository search denials outside /repos. After losing access,
drop old rows, counts, names, links and pending submissions. Revalidate
source links even if the fork remains visible. Preserve authorized drafts
across transient refresh errors. Keep actions unavailable until the
server confirms the current capability.

Use /repos/{id}/projects and /repos/{id}/projects/{project} for a list
and board. Provide a title/number picker and a keyboard-selectable column
on each card. Stack columns with headings on narrow layouts. Offer direct
links to source issues and PRs. After an explicit move, return focus to
the card. After removal, focus the next card or the column heading.

For search, preserve filters and pagination in the URL. Show coverage,
failures, branch and revision. Filter symbol references to likely definitions
on request. Link each hit to the existing Code line with its captured OID,
preserving a return to the original query and mode even after a push.
Never reinterpret a regex as a literal on return. Keep previous private
results out of persistent storage. Follow the existing loss-of-access rules.

Use /search/code with the API query fields and optional definitions=1
for the symbol-only display filter. Preserve filters when paging. Clear
the cursor when changing filters. Show each repository as an expandable
row with name, branch, short OID and match count or failure. Distinguish
zero hits from zero likely definitions. Preserve empty matching lines.

On the Code link, use ref, path, line and oid for the hit. Carry origin=code,
q, mode, optional scopeRepo and scopeRef, before and definitions for the
return link. Keep scopeRef absent for an implicit default branch.
Rebuild recognized local routes only. Never forward display parameters to
the API or include excerpts in a URL. Requery on return and compare OIDs
before highlighting. Keep the existing repository-local literal search
flow for links without origin=code.

CLI uses the same operations and receipt conventions. Extend --anonymous
only to repo resolve, repo social, profile show, profile repos, profile
activity, project list, project show and code-search.
Allow visitor Repo objects in nested public results. Use the server's
scan cursor, even when the final displayed row has a different ID.
Preserve the API response in --json unless filtering explicitly. In human-readable symbol results
distinguish likely definitions and references. Offer --definitions for
symbol mode only, filtering each row's hits in both output formats while
retaining empty rows and the cursor. Never execute a regex in the CLI.

- explore [--query TEXT] [--kind all|original|fork] [--before ID]
- repo resolve OWNER/NAME, repo social R, repo rename R NAME, repo fork R NAME
- repo pending-forks [--before ID], repo cancel-fork ID --confirm NAME
- repo star R, repo unstar R, repo stargazers R [--before ID]
- starred [--before ID], activity [--before ID]
- profile show USER, profile edit --bio TEXT, profile repos USER [--before ID],
  profile activity USER [--before ID]
- project list R, project create R --name NAME, project show R ID,
  project move R ID issue|pull NUMBER triage|planned|active|done|none
- code-search --query TEXT --mode literal|regex|symbol [--definitions] [--repo R [--ref REF]]
  [--before ID]

## Acceptance

Create a public repository, fork it as another account and verify independent
refs after further pushes. Rename the original twice. Confirm the first URL
still fetches and obeys current writer rules, and the reserved name cannot
be claimed. After unpublishing, check public discovery, contribution counts,
old remotes, stars, activity, search and nested links for information leaks.
Verify profile history across both migrated and new activity. Test a stale
board retry after another move. Search for matching lines in an original
and fork, follow a definition, then move the branch and return to the query.
Restart after an interrupted fork with no client state. Recover by name
from the pending list, then test a separate cancellation with a hidden
source. Reuse that name and replay both old requests. Delay a search
between selection and Git, switch the repository to private, push and
scan a temporary revision, restore the old tip and republish. Both scoped
and multi-repository searches must discard the temporary result.
