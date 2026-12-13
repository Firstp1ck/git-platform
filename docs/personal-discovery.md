# Finding and returning to repositories

This proposal follows [Firstpick’s GitHub feedback](github-research/firstpick-feedback.md).
It extends the existing [discovery](discovery.md) and [account](identity.md)
rules. Firstpick requested better filters, more than six pins, a useful
Feed, a switcher with up to 15 recently changed repositories and the
README above the file tree. The exact filters, 12-pin limit and ranking
rules below are design choices to test.

## Repositories and Stars

Open the signed-in homepage on Repositories. Give search, New repository,
Stars and Feed a visible place. Keep Activity and Inbox available. No
chat prompt or recommendations ahead of the repository list.

Use the same search form on Repositories and Stars. Repositories starts
with memberships, including owned repositories. Stars starts with all
readable starred repositories. Search the whole collection before paging.
For example, a developer should be able to find a Python project starred
last year by typing part of the name, excluding their own projects and
selecting projects changed in the last month. The time filter concerns
changes to the repository, independent of the date it was starred.

- Match a literal substring of owner/name using Explore's grammar.
  Combine it with exact owner, mine or others, role, visibility, fork
  status, language, minimum stars and change within 7, 30 or 90 days.
  Hide fork provenance when the parent is unreadable. Match the existing
  Explore treatment of those forks.
- Sort by last change, owner/name or star count. On Stars also support
  most recently starred. Always show the current sort and active filters,
  including on a phone. Removing one filter preserves all the others.
  A new query starts on page one. Back, Forward and sign-in preserve the
  search. Distinguish an empty collection, zero matches, unknown language
  coverage, access loss and a failed load.
- Keep earlier list and star endpoints compatible. Use a separate paged
  read for the new controls. Apply the same filters and ordering in the
  CLI, including JSON output. Never quietly filter just the current page.
  With an older host keep ordinary lists usable and explain missing
  filters. Do not label partial matches as complete.

## Public pins

An unrestricted account can select up to 12 ready, public repositories
it owns or has starred. Include other owners' forks without requiring
a contribution. Show the two sources separately in a searchable picker
and deduplicate by repository ID. Explain why a readable private item
cannot be shown publicly. Never reveal an inaccessible item or star.
The picker may show more eligible items than the number of slots.

Save the ordered list atomically. Moving an entry works from the
keyboard. Show remaining space and keep removal available when full.
Offer an explicit confirmation before the first public pin, explaining
that both the selection and the profile biography become public. Require
the same confirmation in the CLI. A public pin can make an otherwise
hidden profile discoverable. Preserve the distinction between pins,
owned repositories and recorded contributions.

Check current eligibility and version before saving a replacement.
Return a conflict on a stale version and offer a comparison with the
saved list. Protect writes with the existing request receipt. Replaying
a lost response cannot replace a newer list. Making a repository private
removes it from every profile, even for its owner. Unstarring another
owner's repository drops it from that user's pins. Make those removals
and version advances transactional. Reversing the visibility or star
change never restores a pin automatically. Recompute profile visibility
for the viewer on every read, including under a scoped token.

## Feed

Feed is a separate destination for personalized suggestions. Activity
remains a chronological record. Use the languages of the viewer's owned
public repositories as the initial signal. Exclude the viewer's own
projects, existing stars and projects without a language overlap. Rank
by the number of shared languages, then most recent known change, then
repository ID. Show the overlap directly, for example “You use Python
and TypeScript in your public projects.” Show fewer results when there
are fewer good matches. Link to Explore when no suggestion qualifies.
Do not include private work, send source to a recommender or record
page visits as interest signals.

Estimate languages using a bounded scan of file names at a known branch
tip. Count regular files by recognized extension, without opening blobs.
Show the basis of the estimate. Cache by repository ID, visibility
version and tip. A changed tip or audience invalidates the cached answer.
A failed or incomplete scan is unknown. Keep ordinary lists and Code
available while the index catches up. Include a way to rebuild the
index on upgraded installations without changing the reported last
change. Verify coverage and ranking with disjoint project sets.

## Switch repository

On opening the switcher show at most 15 distinct readable projects from
memberships and Stars, ordered by most recent known change. Mark the
current repository in place if it qualifies. Show when and why each row
moved. Search must also find eligible projects beyond the first 15.
Closing with Escape returns focus to the trigger.

Count a changed branch or tag, a verified merge, a published release,
or a new issue, PR, general comment, line discussion or reply. Use the
server's observation time. Visits, clones, failed pushes, retries,
cache rebuilds and personal stars never bump a row. A mixed push counts
if an allowed ref changed. A late recovery must not displace a more
recent event. Use a deterministic tie-breaker. Preserve unknown times
for older repositories with no recorded events rather than dating them
all at upgrade time.

Compare branch and tag refs under the existing writer lock. Before
receive-pack record enough information to reconcile an interruption.
A Git reply may already have been sent when bookkeeping fails. Preserve
Git's outcome and repair the observation on recovery. Keep scans bounded
and avoid holding SQLite during Git work. Exercise interruption after
the ref update, a tag deletion, a forced push, protected branch rejection,
16 eligible repositories and membership revocation.

## Code

At a branch root show the branch and revision, a Jump to files link,
the expanded README and then the file tree. Resolve both from one Git
commit. Select an exact README.md first, then README, then README.txt,
with a deterministic fallback for case variants. Never follow a symlink.
Use existing preview bounds. Preserve whitespace, heading structure
and fenced code without executing raw HTML or fetching remote images.
Keep the tree usable if there is no README or it cannot be previewed.
Show the reason for a skipped preview. A failed README must not hide
files or the clone command.

Keep direct links to files, lines, subfolders and pinned tags working.
Test a concurrent push and a visibility change between reading the tree
and rendering its README. Check narrow screens, keyboard focus, 200%
zoom and a long document. Tags and Releases remain separate destinations
as described in [distribution](distribution.md).

### Language coverage when a scan stops

For the first implementation, test a two-second scan limit, 4 MiB of
recursive tree output and at most 50,000 regular files. The first limit
reached stops the scan. Ignore symlinks and submodules. Count a file
once at each path even when several files have identical contents.
Discard all partial counts on overflow or timeout.

Keep an unindexed repository in results when no language filter is
active. When filtering by language, report how many otherwise matching
repositories lack an estimate. When ranking Feed suggestions, exclude
unknown signals and candidates. Distinguish missing coverage from a
complete search that found no shared languages. Recheck visibility
before counting gaps. Never expose private filenames or repository names
in a public coverage message.

## Repository and star queries

Keep GET /repos and GET /starred intact. Add GET /library and
GET /library/stars under /api/v1 for signed-in users. Apply the same
membership and star rules as the original endpoints, including scoped
credentials. Return the effective Repo, never an inferred role from a
filter. Use the following optional parameters on both lists.

| Parameter | Accepted values |
| --- | --- |
| q | Literal owner/name substring using the Explore rules |
| owner | Exact lowercase username slug |
| ownership | all, mine, others |
| role | all, owner, writer, reader, visitor |
| visibility | all, private, public |
| kind | all, original, fork |
| language | One language key from the filename mapping below |
| min_stars | Canonical nonnegative decimal, up to 18 digits |
| days | 7, 30, 90 |
| sort | changed, name, stars, or starred on Stars only |
| page | Canonical positive decimal, up to nine digits, default 1 |

Reject duplicate, empty, unknown or invalid values with 400
invalid_input. Omit unused parameters. Combine all supplied filters.
Ownership uses the actual owner ID even for a scoped token. Role uses
the effective permissions. Contradictory filters yield zero results.
The days cutoff includes the instant exactly that many 24-hour periods
before the server read. Exclude unknown dates from this filter.

Return {items,page,next,total,unknown}. Use 25 rows per page, no
snapshot across requests and null next on the last page. Beyond the
last page return an empty list with the requested page and the real
total. Count total after all filters. Count unknown estimates after
all filters except language. Apply permission checks to both counts
and rows in the same database snapshot. Each row contains repo, stars,
starred, fork, languages and change. Use null languages for an unknown
estimate and an empty array for a completed scan with no recognized
languages. Use null change when the time is unknown.

Sort by newest change first on Repositories and by newest star ID first
on Stars. Name sorts by owner then repository name in ascending ASCII
order. Star count sorts descending. Put unknown dates last. Break
remaining ties by descending repository ID. Recheck filters and counts
on every navigation. Preserve the selected query when changing pages.

## Language estimates

Use main when present. Otherwise use the first branch in Git ref name
order. An empty repository has a known empty estimate. Ignore tags.
Match the final filename suffix in ASCII case-insensitive form.

| Key | Extensions |
| --- | --- |
| c | .c, .h |
| cpp | .cc, .cpp, .cxx, .hpp |
| csharp | .cs |
| go | .go |
| java | .java |
| javascript | .js, .jsx, .mjs, .cjs |
| kotlin | .kt, .kts |
| php | .php |
| python | .py, .pyi |
| ruby | .rb |
| rust | .rs |
| shell | .sh, .bash, .zsh |
| swift | .swift |
| typescript | .ts, .tsx, .mts, .cts |

Return an array of {language,files} with positive counts ordered by
descending files then ascending key. Count each language once for Feed
overlap, irrespective of project size. A file ending in .d.ts counts as
TypeScript. Use raw filenames so an unrelated non-UTF-8 path cannot
invalidate the estimate. Never store paths in the index.

## Worked example

In the [library example](fixtures/personal-discovery.json), lab owns
guide and relay. A Python filter keeps guide, shows one match and
reports one unknown estimate. The private relay contributes nothing to
Feed even if its index later contains Rust. The user has starred
alex/example, a public fork that is eligible for a profile pin. Feed
suggests alex/parser because it shares Python and TypeScript with
guide. Display the shared keys in alphabetical order. In this example
the switcher starts with alex/example because the release at 18:09 UTC
is newer than the push to guide at 18:07 UTC.

## Pin editor and profile reads

Use GET /account/pins for the unrestricted account's ordered list of
Repo objects in {version,items}. An empty list starts at version 0.
Use the existing library lists as the picker with ownership=mine on
Repositories and ownership=others on Stars. Show the twelve slots
independently of the current search page. Identify the owner on every
entry. A private row is disabled in the picker, with an explanation.

POST /account/pins replaces the whole list. Require the existing UUID
request_id and three string fields. Use version as the canonical decimal
version from GET, ids as a comma-separated list of distinct positive
repository IDs in display order or the empty string, and confirm as
public or the empty string. Require public when an empty list becomes
nonempty. Explain before confirming that the list, profile and current
and future biography can be visible to anyone. Show the same warning
on the biography editor. A private repository cannot be published from
this screen.

Check unrestricted authority and exact receipt replay before validating
a new submission. Reject malformed fields and missing confirmation with
400 invalid_input. A thirteenth ID gets 413 limit_exceeded. In one write
transaction compare version before checking the current selection.
Return 409 pins_changed for stale edits. A missing, inaccessible, private
or otherwise ineligible selection gets the same 409 pin_unavailable
without identifying the failed ID. Save the order and increment version
once if it changed. A valid no-op keeps the version. Both return
{ok:true} and record a receipt. Refetch the editor after success or
conflict. Never merge or reapply a stale list without a fresh decision.

Add GET /people/{user}/pins with {items} in display order. Apply the
existing profile eligibility test on the profile and each child route,
adding the presence of at least one public pin readable by this viewer.
Keep the original profile fields and counts. If the test fails, use the
same 404 not_found as a missing person. Filter before serializing rows.
Return no positions, total, private editor version or hidden gaps.
An unrestricted owner can still read their empty profile. A scoped
reader cannot qualify through an unrelated pin.

The new pin write uses the dedicated CLI and editor only. List all
three operations in the API catalog and leave the general POST
allowlist unchanged.

## Feed and repository switcher reads

GET /feed requires an unrestricted account. A guest gets 401
auth_required and a scoped credential gets 403 forbidden. Take no
parameters. Return {items,signals,unknown_sources,unknown_candidates}.
Signals are distinct ascending language keys from owned ready public
repositories with complete estimates. Candidates are other owners'
ready public repositories the user has yet to star. Count unknown
estimates separately for the source and candidate sets. Return at most
25 suggestions using the Feed order above, with unknown dates last and
larger IDs first on ties. A suggestion extends the library row with
overlap, the nonempty sorted intersection with signals. Show how to
reach Explore even with no signals. Give Feed its own navigation link
and keep the signed-in homepage focused on repositories.

GET /recent requires authentication. Accept only optional q using
Explore's grammar. Start with the union of the two library collections,
deduplicate by repository ID, match q and sort by descending change time
then descending repository ID. Put unknown times last. Return {items,
more} with at most 15 library rows and a boolean indicating whether
a narrower query could help. Never count the active repository twice.
When more is true, offer search across the entire eligible set. Keep
the current repository out of the results if it no longer qualifies.

For both reads, apply current authorization, membership, publication,
star and language checks in one short SQL transaction. Never invoke
Git, refresh an index or make a remote request on these paths. A change
is null or {at,kind}. Use a UTC timestamp and one of push, merge,
release, issue, issue_comment, pull, comment, thread or reply.
Use the corresponding human action in the clients. Keep raw ref names,
commit messages, issue titles and actor names out of this summary.

Add these reads and the two library collections to the API catalog.
All four allow general single-page GET. Feed and recent are bounded
views with null paging. Both library lists have response object,
cursor page, order ascending, max 25 and opt_in false. Their page
numbers increase regardless of the selected sort. Keep the three
existing field projections unchanged.

## README and root files at one revision

Add GET /repos/{id}/overview?ref=BRANCH to the catalog as a readable,
unpaged object with general GET enabled. Use the existing branch syntax,
ref_not_found response and repository access rules. Accept only ref.
On a branch root, use this call in place of the root tree read. The
response extends the tree's {oid,items} with readme, which is null
when no candidate exists or {name,kind,text} for the chosen entry.
The outer oid identifies the commit for both parts.

Resolve the branch once. Enumerate the root at that commit and retain
the object IDs internally. Try regular files first. Among them prefer
the exact names listed above in order, then ASCII case variants in
the same order, breaking ties by ascending raw filename bytes. If
only directories, symlinks or submodules match, return unsupported
for the best match without opening it. Read the selected blob by
object ID. Apply the ordinary 512 KiB binary and UTF-8 preview rules.
Use text only for kind text. Return null text for binary, too_large,
unsupported and unavailable. Use unavailable for a failed blob read
after a successful tree listing. If adding the preview would exceed
8 MiB of encoded JSON, drop its text and return too_large. If the
tree itself cannot fit, return 413 limit_exceeded.

Keep Git work outside SQL. Recheck identity, read permission and the
captured visibility version in a short transaction before returning a
result or Git error. Current denial takes precedence. If the version
changed but the repository is still readable, return 503
service_unavailable and discard the captured data. A concurrent push
can leave a coherent earlier commit on screen. Refresh replaces both
the list and the README together.

For older servers only, 404 not_found on overview falls back once to
the ordinary root tree. A missing branch, hidden repository, changed
audience or failed authorization must never trigger that fallback.
Keep the previous subfolder, file, line and tag routes. A plain README
or README.txt uses wrapped preformatted text. In Markdown recognize
at least headings and fenced blocks. Display unsupported markup as
literal text. Keep images and embedded HTML inert. Give the tree a
focus target and preserve keyboard access to Jump to files, even with
a long README.
