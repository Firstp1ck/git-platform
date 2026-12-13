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
