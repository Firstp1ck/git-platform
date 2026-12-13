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
available even if an estimate stays unknown. Include a way to rebuild the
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

Run `git ls-tree -r -z --full-tree OID` against the selected commit.
Allow two seconds, at most 4 MiB of raw output including record headers
and NUL separators, and at most 50,000 files with mode 100644 or 100755.
Include regular files without a recognized suffix in that limit. Count
each path once even when several files have identical contents. Ignore
symlinks and submodules. Discard all counts on overflow or timeout.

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
remaining ties by descending repository ID. Star IDs stay private.
Verify the star order on the server and in live acceptance. Clients
preserve that order without inferring it from repository IDs.
Recheck filters and counts on every navigation. Preserve the selected
query when changing pages.

## Language estimates

Use main when present. Otherwise use the first branch in Git ref name
order. An empty repository has a known empty estimate. Ignore tags.
Match the final filename suffix in ASCII case-insensitive form.
Require at least one byte in the basename before the final dot. A
file named .py has no language, while .config.py counts as Python.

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
entry. Explain that projects owned by someone else must be public and
starred, including projects where the user is a collaborator. Disable
private rows and explain why they cannot appear on a public profile.

POST /account/pins replaces the whole list. Require the existing UUID
request_id and three string fields. Use version as the canonical decimal
version from GET, ids as a comma-separated list of distinct positive
repository IDs in display order or the empty string, and confirm as
public or the empty string. Accept public on any valid write, including
a clear. Require it only when an empty list becomes nonempty.
Explain before confirming that the list, profile and current
and future biography can be visible to anyone. Show the same warning
on the biography editor. A private repository cannot be published from
this screen.

Check unrestricted authority and exact receipt replay before validating
a new submission. Reject malformed fields with 400 invalid_input.
A thirteenth ID gets 413 limit_exceeded. In one write transaction
compare version first. Return 409 pins_changed for stale edits, even
when automatic removal of the last pin now requires confirmation.
Then check required confirmation (400 invalid_input on omission) and
eligibility. A missing, inaccessible, private or otherwise ineligible
selection gets the same 409 pin_unavailable without identifying the
failed ID. Save the order and increment version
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
is null or {at,kind}. Use the Activity created_at format for at, a UTC
timestamp ending in Z with optional milliseconds. Compare full stored
times on the server. Clients preserve server order when serialized times
match. The kinds are push, merge, release, issue, issue_comment, pull,
comment, thread and reply.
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

## Recording changes and recovering after a restart

Keep one latest change per repository. Compare UTC timestamps first.
For equal timestamps prefer the later kind in this order, from lowest
to highest priority.

    push merge release issue issue_comment pull comment thread reply

Use the six Activity sources' creation times and the release creation
time. Use SQLite insert triggers on Activity and release rows so every
creation path updates the summary in the same transaction. Activity
stores a source ID. Read created_at from that source. Keep the existing
Activity triggers intact.
Record a verified merge only when publication changes to merged. Store
the time the writer entered publishing with the intent, so a later
reconciliation cannot put it ahead of a newer discussion. Never use
the time a merge entered the queue. Make the comparison and update
atomic. No new entries go into Activity, Inbox or webhook deliveries.

### Git writes

Only the service writes refs in a running installation. Use the existing
repository lock and keep its descriptor open in Git writers. Take no
Git snapshot inside a SQL transaction. Ignore HEAD, private merge
evidence and all refs outside refs/heads/ and refs/tags/.

1. Under the lock, resolve any earlier interrupted receive before the
   next ref mutation, including publication of a merge. Keep the existing
   merge recovery and branch protection checks. An unresolved merge must
   still prevent a push. Apply the receive check at the start of
   merges.reconcile under the writer lock. Both process_merge_queue
   and reconcile_merges enter there directly. Neither may bypass it.
2. Before receive-pack, hash the raw bytes of the ref list ordered by
   full ref name. Use SHA-256 over rows containing the raw object ID,
   a space, the full ref name and LF. Use the raw output of
   `git for-each-ref --sort=refname --format='%(objectname) %(refname)' refs/heads/ refs/tags/`
   without decoding names. An empty list is valid. Use the
   supervised Git adapter with a fresh two-second deadline and a 64 MiB
   output limit per snapshot. Do not reuse a deadline from before the
   potentially 60-second receive.
3. After the snapshot recheck push authority and save a pending record
   containing the digest and server time in one transaction. Hide the
   language estimate while a receive or merge publication is pending.
   If saving fails, do not launch the writer. Never log ref names.
4. Once Git stops, compare a second snapshot under the lock if the
   baseline is known. This also applies on a transport error.
   If the supervisor kills a process group and
   cannot confirm the writers have stopped, retain the pending record.
   Recover only after releasing and reacquiring the lock. A surviving
   writer still holds the inherited descriptor. In one transaction
   apply a push change at the saved start time only if the digests differ,
   invalidate any out-of-date estimate and clear the pending record.
   Keep the Git response intact even when later bookkeeping fails.
   A successful push with no changed branch or tag has no effect on
   recency.
5. After interruption use the same comparison under the lock. Never run
   receive-pack again. If the final read or SQL write fails, keep the
   pending record, report the repository ID to the operator and leave the
   language estimate unknown. Refuse a subsequent ref write with 503
   service_unavailable until recovery can resolve the record.

If the initial ref list is too large or unavailable, keep Git usable.
Store an explicit unknown baseline before launching Git. Once the
writer has stopped, skip the final listing for an unknown baseline,
including on restart. In one transaction clear the pending record and
invalidate the estimate. Preserve the previous last known change and
report the gap to the operator. A second listing cannot establish
whether the push changed a ref.

If a pending final snapshot exceeds the fixed byte limit,
finish it as the same documented gap so even a deletion that brings the
repository back under the limit can proceed. Never treat a failed read
as an empty list.

If the final listing keeps timing out, the operator may run
`manage.py refresh_discovery REPO_ID --accept-gap`. Require one
repository ID and reject --all with this option. Acquire the same
writer lock and retry the pending observation normally first. Only if
that final snapshot times out again may the command finish the pending
receive as a gap. In one transaction remove the pending record and the
estimate, retaining the prior last change. Report the repository ID and
that the push time is unknown. Skip indexing on this invocation. This
never edits refs, resolves a merge, ignores a busy lock or suppresses
a database or Git error other than that timeout. If no receive is
pending, perform an ordinary refresh. Later pushes can proceed even
when the next initial snapshot needs the unknown-baseline rule.

When a pending receive cannot be resolved, both merge commands must
report the repository ID and direct the operator to
`manage.py refresh_discovery REPO_ID`. Mention --accept-gap only for
a final listing timeout and explain that accepting the gap loses the
push time. Distinguish this from a busy writer or an unresolved merge.

A landing or automation request that rechecks a saved receipt under
the writer lock can also encounter a pending receive. Return 503
service_unavailable if that check cannot complete. Clients retain the
original request ID and payload. Never treat this error as proof that
the original request failed or execute the operation again on replay.

### Refreshing estimates

Use the writer lock to serialize scans against ref changes. On publish
of a new empty repository store a known empty estimate. Attempt a bounded
refresh after a changed push, verified merge, completed fork and change
of visibility. Run it after the write commits. Reuse a held lock or
acquire it after leaving the transaction. Never acquire the lock while
holding SQLite. Do not turn a committed operation into a reported
failure because its estimate is missing. A busy lock or a failed
refresh leaves the estimate unknown until another qualifying write or
an operator refresh succeeds. Report the ID for repair. Suggest a
periodic refresh_discovery --all to operators. There is no implicit
background worker. Never copy private estimates across a visibility
change.

Read the selected branch tip under the lock, then scan that commit.
In a short transaction publish counts only for the same ready repository
and visibility version with no unresolved writer. Discard previous counts
on a changed tip, version mismatch or failed scan. Limit the index to
one current estimate per repository and one positive count per language.
Allow zero rows for a known empty estimate. Never reuse a private
estimate after publication. Library and Feed reads use SQL only.

Hide cached estimates on every read while a receive is pending or a
merge attempt is publishing or recovery_required. Retain the cache
during that interval. A confirmed unchanged push or failed unpublished
merge can expose it again if the tip and visibility version still match.
Invalidate the old estimate before clearing the pending state for a
changed or uncertain tip.

Provide `manage.py refresh_discovery REPO_ID` and an explicit `--all`
alternative for an upgrade. Require exactly one of these. Visit ready
repositories in ID order, one lock at a time. Reconcile pending receives,
respect unresolved merge recovery and rebuild estimates. Report IDs and
counts for refreshed, incomplete and failed repositories. Continue
past a busy repository.
Exit nonzero for busy locks, unresolved writes or operational failures.
Exceeding a filename scan limit alone reports incomplete coverage and
exits zero. Repeating the command leaves recency unchanged except for
the first recovery of an actual ref change.

### Upgrade and rollback

Migration 0012 follows 0011. Keep the existing tables and triggers
intact. A legacy merge in publishing or recovery_required lacks a
reliable publication start time. Before changing the schema, refuse
the upgrade and identify affected repository IDs. With the old release
and writers stopped, resolve each with reconcile_merges and rerun the
upgrade. Backfill the latest known changes from Activity source rows,
releases and the existing verified “Merge pull request” audit events.
Historical audit times approximate publication and can reflect later
verification. New merges record the start of publication.
Leave all other change times unknown. Never read Git from the migration.
Run the refresh command after upgrade. Include this step on an offline
restore after checking merge recovery.

Enforce one pin per repository and slot for each user with slots 1–12.
Reject ineligible pin inserts and updates. Guard against replacements
that bypass eligibility or version advances. Enforce automatic removals
when a repository goes private, loses ready status or loses a required
star, including direct SQL changes. Keep the existing ability to mark
a repository unready. Invalidate its language estimate and never restore
pins on returning to ready. Prohibit changing a star's ID, user or
repository in place. Guard replacement by both ID and user/repository
pair. Advance each affected editor version once per automatic removal.
Gaps in position after automatic removal have no public meaning.
Keep pin versions nonnegative and monotonic. Bound submitted versions
to 18 decimal digits and repository IDs to the existing positive ID
grammar. Reject duplicate IDs and embedded spaces.

A clean reverse and reapply must preserve the older guards. Refuse
reversal with any saved pin order or version, pin receipt including a
no-op, pending receive, unresolved publication time or recorded push
time that cannot be backfilled. Compare the current latest change
with the same historical backfill a fresh migration would compute.
Refuse reversal if any kind or timestamp would differ, including a
merge whose later audit entry would displace a more recent discussion.
Use “Removing personal discovery would discard” in the refusal.
Disposable language counts can be rebuilt. Restore the matching offline
database and repositories together to roll back an installation with
new state.

## CLI

Keep the existing `repo list`, `starred`, `profile show`, `tree` and
`activity` commands unchanged. The new commands below also support
named accounts and JSON output. ID means a numeric repository ID.

```sh
gp library repos --ownership mine --language python --days 30
gp library stars --ownership others --kind fork --sort changed --page 2
gp recent --q relay
gp feed
gp profile pins alex
gp pins show
gp pins set --version 0 --ids 8,10 --confirm-public
gp pins set --version 1 --clear
gp overview 10 --ref main
```

Accept each library query key as a flag, using --min-stars for
min_stars. Use --q on both collections and recent. Print total matches,
current page, next page if any and missing estimates separately in
human output. Explain what each change time means. Show the language
overlap for each suggestion and unknown coverage even on an empty Feed.
Show the README before listing the files in overview and retain the
usual escaping for untrusted terminal text. Allow --anonymous on
profile pins and overview. Require ordinary authentication elsewhere.

Pins show returns the editor. Pins set requires --version and exactly
one of a nonempty --ids list or --clear. Reject --ids "" and
--clear with --confirm-public locally as usage errors. Send empty ids
for clear, public for --confirm-public and empty confirm otherwise.
Accept --request-id for an exact retry. Before sending a confirmed save,
print the public biography warning to stderr, including in JSON mode.
Human success refreshes the editor separately. A failed refresh does
not imply a failed save. JSON success is always the original
receipt. On a conflict direct the user to pins show. On 404 not_found
for an unavailable new route, keep the normal exit 1 and point to the
existing commands where applicable. Never drop a requested filter to
produce a successful result on an older host. For gp profile pins USER
a 404 not_found can also mean the person is hidden or absent. Explain
both possibilities in human output and suggest gp profile show USER.
Preserve the original error in JSON mode.

### Catalog entries

Use version 1 with the existing descriptor names. All seven reads allow
the general client. Only the two library pages have paging descriptors.
For /library and /library/stars only, teach gp api to accept the
ascending page descriptor with response object, max 25 and opt_in false.
Allow a single GET including --query page=2. Reject --paginate, which
requires a descending before cursor. An older gp can still consume
the catalog and use familiar operations. Keep the nine excluded reads
and 14 permitted general writes unchanged.

Validate the library envelope in both gp api and the dedicated commands,
even though the catalog labels it object. Validate a supplied page
against the nine-digit grammar. Require exactly items, page, next, total
and unknown. The page must match the requested integer (default 1).
Both counts must be nonnegative integers. Booleans never count as
integers. Require a list of objects with exactly
`min(25, max(0, total - (page - 1) * 25))` rows. Require next to equal
the integer page + 1 when total exceeds page * 25 and null otherwise.
Reject an inconsistent success as invalid_response with exit 3.

Keep fields empty. Pin replacement has account access, response object,
receipt replay, client false and body confirm, ids, request_id, version.

| GET | Access | Response |
| --- | --- | --- |
| /library | member | object |
| /library/stars | member | object |
| /recent | member | object |
| /feed | account | object |
| /account/pins | account | object |
| /people/{user}/pins | public | items |
| /repos/{id}/overview | read | object |

## Web routes and recovery

Keep / for signed-in Repositories and /starred for Stars. Use the
library query parameters directly in the address, including page.
Preserve a nonempty query on / through the login redirect. The public
Explore search keeps its own controls. Accept a legacy before cursor
only as the sole parameter on /starred, using the existing positive
ID grammar. Keep those links on the original list until a new search.
Provide a link back to the first page. Reject mixed cursors, before on
/, duplicate or unknown keys, empty keys or values and sort=starred on
/. Explain the error and offer to clear it. Changing sort or any filter,
including removing a single chip, resets the page to 1.

Add /feed and /account/pins to authenticated routes and the sign-in
return list. Link the pin editor from Account and only from the signed-in
user's own profile.
Show pins above the repository and activity tabs on /people/{user}.
Fetch the profile and pins independently. A profile with zero owned
repositories and zero contributions can still have public pins. Keep
the ability to read a profile when an older host lacks the pins route.

A pins 404 can also mean the person just lost their last public pin.
Immediately hide the biography, pins and profile lists. Ignore older
in-flight replies and request the profile again. Only a fresh success
can redisplay the profile. A 404 on that read means the person is
unavailable. On success check the public catalog for the pins route
to distinguish an older host from a transient change. Offer a manual
retry when support is present or uncertain. Avoid automatic retry loops.
A 404 from any profile tab likewise clears stale profile details.

Keep unsaved pin order in memory across picker searches and temporary
failures. On a conflict show the current order separately, remove names
and links for inaccessible entries and require an explicit choice to
start again. Protect the edit on navigation. A lost acknowledgement
offers the same UUID and payload. Recheck eligibility after a star
or visibility change. Clear account data on confirmed access loss or
sign-out, including cached search suggestions and open menus.

Show Switch repository in a signed-in repository workspace. Open it
with the keyboard, load recent on each open and provide a labelled
search. Keep the trigger, search and results reachable on a narrow
screen. Ignore a late result for a different query, account or workspace.
Never offer a stale destination as the current selection.

On 404 not_found for a new route, isolate the unavailable feature.
On the home and Stars pages offer an explicit link to an unfiltered
legacy list whenever any library parameter was supplied, including
sort or page alone. Only a visit with no query can load the old list
automatically with a notice. Keep existing sign-in and
repository denial handling for 401, 403 and 404 repository_not_found.
Do not treat a missing person as a missing host feature.
