# Finding projects and contributing

A reader can follow a reviewer's name to their work, look up a symbol
in another project, save a repository and fork it into their own account.
A maintainer can rename the original without breaking old remotes and
organize issues and reviews in a project. Keep Activity separate from Inbox.

This draft describes the [discovery and contribution plan](../plans/planned/research-workflows.md)
after [identity](identity.md). The examples behind it are [developer
accounts 2, 4, 5 and 14](github-research/developer-perspectives.md) and
[discussions S05, S16, S21 and S22](github-research/github-praise-research.md).
A Git author string alone cannot prove an account made a contribution.

## Shared behavior

See the [example responses](fixtures/discovery.json).
Keep the existing API prefix, Repo shape, ID routes, receipt checks, CLI
output and origin restrictions. R means /repos/{id}. Check access before
looking up a resource and before sorting, counting or paging. Readable
means current public or member access intersected with credential scope.
Exclude pending repositories. Never return a hidden source's name, ID or
activity in a child, search, profile, counter or autocomplete.

Unless stated otherwise, paged lists use {items,next}, 50 entries and an
optional exclusive before ID, newest first, as in the inbox. Every new
POST accepts a request_id UUID alongside its named string fields. Return
200 and {ok:true} unless otherwise specified. Check current permission
before replay. Repeated writes keep their original result even when a
newer action has changed the current value. Refetch current state after
a write. Use the existing limits and errors for invalid input, denial,
conflict and overflow. Preserve all Stage 2 commands and responses.

## People, stars and discovery

- GET /explore keeps its public-only default. Optional q matches a literal
  ASCII substring of owner/name ignoring case, 1–129 characters.
  Optional kind is all,
  original or fork. Count a project as a fork only when its source is
  readable. Use this rule for search ordering too. Filter before paging.
  Add GET /starred for one's own
  currently readable stars, a page of Repo ordered by descending Repo ID.
  Require authentication. Scoped tokens see only their allowed repository.
- GET R/social gives {stars,starred,source,can_star,can_fork}. Count unique
  stars. Starred is false for guests. Source is null or a readable Repo.
  A hidden original looks the same as an absent one. No public list of
  private stars. An unrestricted account can star any readable repository.
  Set can_star for that case and can_fork only if the source is also public.
  POST R/star {state} takes starred or unstarred. Enforce one star per
  account and repo. GET R/stargazers returns a page of {id,user} in
  descending star ID to members only. Explain before starring that members
  can see the username. Removing a star removes that entry.
- GET /people/{user} returns {user,bio,projects,contributions}. Projects
  counts readable repositories owned by the account. Contributions counts
  visible authored activity as defined below. Show a profile only to
  self or when at least one of these counts is positive. Otherwise return
  404 not_found, including unknown accounts. A scoped credential gets no
  self exception outside its scope. Bio defaults to an empty string.
  POST /account/profile {bio} replaces one's public biography, at most
  500 code points, empty to clear. Require an unrestricted account and
  explain visibility before submission.
- GET /people/{user}/repos returns a page of readable owned Repo.
  GET /people/{user}/activity returns a page of that person's visible
  contributions. Apply the profile visibility rule to both.
- GET /activity requires authentication. Show contributions in current
  memberships and readable starred projects. Never change inbox state.
  Filter both activity surfaces using current access. Use an immutable
  increasing activity ID, actor and foreign keys to actual authored rows.
  Record issue, issue_comment, pull, comment, thread and reply in the
  same transaction as the source, exactly once, including a deterministic
  backfill ordered by timestamp, kind and original ID. No private audit,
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
name, and audit the change. Renaming to the current exact name is a no-op.
Use a single namespace per owner across pending creations, forks, current
names and aliases. Reject collisions with 409 repo_exists, including a
return to a reserved name. Existing issue, thread, grant, notification
and retry links retain their IDs. Keep old operator references usable.

POST R/forks {name} requires a signed-in unrestricted account and a public
source. Return {id} for a new private repository in the caller's namespace.
For a visible private source return 403 forbidden. Do not let a private
project be published via a server-side fork. A public fork copies only
the Git branches and tags of the public source at clone time. No grants,
credentials, hooks, config, private refs, issues, SQL history or shared
object storage. Use a bounded bare Git transfer over the local Git
protocol without local hardlinks or alternates. Verify the resulting
refs and objects, including empty sources. Never check out code.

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
visible. Order original projects before forks within each page, keeping
descending IDs within each group. Explain page-local ranking in the UI.

Each row is {repo,ref,oid,status,items}. Repo is a full Repo object.
Status ok uses the captured branch and OID and existing {path,line,text}
matches. Empty repositories use empty and null ref and oid. An explicitly
missing branch returns 404 ref_not_found. For a failed scan use too_large,
unsupported or unavailable, an empty items array and null ref and oid.
Never treat a failed scan as zero matches. Enforce the existing 200-line
and 512 KiB raw output caps per repository, plus a shared request deadline
shorter than the clients' timeouts. Mark unscanned rows unavailable on
deadline exhaustion. Do not build unbounded response bodies. Check encoded
JSON against the CLI's 8 MiB limit and report 413 rather than truncate.

Follow the existing q rules. Literal uses fixed text. Regex uses Git's
extended regular expression mode with no backreferences or counted
repetitions. Reject unsupported or invalid patterns with 400 invalid_input
even when no repos are visible. Symbol accepts an ASCII identifier,
returns whole-word references and marks likely definitions with an
additional boolean definition on each symbol hit. Recognize at least
Python def, async def and class and JS/TS function and class declarations
with optional export. Describe these as text matches and explain the
limits of symbol resolution. No user pattern runs in the application process. Use bounded
subprocesses and distinguish malformed expressions from Git failures.

## Web and CLI

Add Activity and Starred for authenticated users, profiles at /people/{user}
from authors in issue and PR views, and an editable bio on Account. Put
public name filtering and a link to /search/code on Explore. Show current
star state, count, fork origin and Fork near the repository identity,
and Rename with a confirmation of the old and new name in Settings.
Expose stargazers to members. Offer copyable clone and upstream commands
without credentials. A renamed remote should lead to its canonical clone URL.
Never mutate a local checkout without an explicit command.

Use /repos/{id}/projects and /repos/{id}/projects/{project} for a list
and board. Provide a title/number picker and a keyboard-selectable column
on each card. Stack columns with headings on narrow layouts. Offer direct
links to source issues and PRs. Keep Code, Issues and Pull requests easy
to reach. Group lower-frequency destinations when space is tight.

For search, preserve filters and pagination in the URL. Show coverage,
failures, branch and revision. Filter symbol references to likely definitions
on request. Link each hit to the existing Code line with its captured OID,
preserving a return to the original query and mode even after a push.
Never reinterpret a regex as a literal on return. Keep previous private
results out of persistent storage. Follow the existing loss-of-access rules.

CLI uses the same operations and receipt conventions. Extend --anonymous
only to repo resolve, repo social, profile show, profile repos, profile
activity, project list, project show and code-search.

- explore [--query TEXT] [--kind all|original|fork] [--before ID]
- repo resolve OWNER/NAME, repo social R, repo rename R NAME, repo fork R NAME
- repo star R, repo unstar R, repo stargazers R [--before ID]
- starred [--before ID], activity [--before ID]
- profile show USER, profile edit --bio TEXT, profile repos USER [--before ID],
  profile activity USER [--before ID]
- project list R, project create R --name NAME, project show R ID,
  project move R ID issue|pull NUMBER triage|planned|active|done|none
- code-search --query TEXT --mode literal|regex|symbol [--repo R [--ref REF]]
  [--before ID]

## Acceptance

Create a public project, fork it as another account and verify independent
refs after further pushes. Rename the original twice. Confirm the first URL
still fetches and obeys current writer rules, and the reserved name cannot
be claimed. After unpublishing, check public discovery, contribution counts,
old remotes, stars, activity, search and nested links for information leaks.
Verify profile history across both migrated and new activity. Test a stale
board retry after another move. Search for matching lines in an original
and fork, follow a definition, then move the branch and return to the query.
