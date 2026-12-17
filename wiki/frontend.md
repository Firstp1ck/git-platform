# Repository browsing and review

A developer should be able to return to the exact file they were reviewing.
Use links for routes, file selection and tabs. The URL keeps the repository,
branch, path or pull request and selected file separate. Back and Forward
restore the selection. Keep code selectable and preserve the reading position
when returning from discussion.

Use / for the list, /login for sign-in and /new for creation. Under
/repos/{id}, use the root for Code with ref, path and view=tree or view=blob
as query parameters. Use /pulls, /pulls/new and /pulls/{number} with tab
and path query parameters for the review. Routes resolve by repository ID.
Code follows the selected branch and shows the actual returned commit
on every read. A saved link follows subsequent pushes to that branch.

## Choose a theme

Use the monitor, sun or moon in the header to choose **System**, **Light**
or **Dark**. On a phone, open **Menu** after signing in. You can also
choose a theme below the sign-in form.

**System** follows your device and is the default. An explicit choice
applies to all tabs for this server in the same browser. If you block
browser storage, the choice lasts until you reload the page.

Open [Account → Appearance](appearance.md) to choose a palette for each
mode and manage your personal themes across devices.

## Finding a repository

Repositories opens after sign-in. Repositories and Stars keep applied
filters and the page in the URL. Search, chip removal and page links move
keyboard focus to the results. Tab reaches the first project or a recovery
link if the server cannot apply the query. Keep advanced filters open
while someone refines a search.

Feed explains which languages a suggestion shares with the user's public
repositories. From Account, select public pins from owned projects and
stars, arrange them in profile order and confirm the audience. If another
edit or a visibility change invalidates that order, let the user compare
their draft with the saved list.

**Switch repository** searches memberships and stars beyond the 15 recent
entries. Retry keeps the query and returns focus to search. Escape closes
the list and returns focus to the button. On Code, show the README above
the root files and give **Jump to files** a keyboard focus target. Both
views use the same commit. See [personal discovery](personal-discovery.md)
for eligibility, ordering and recovery rules.

## From sign-in to review

After sign-in, **Repositories** shows the active account, **Sign out** and
**New repository**. The creation form shows the owner and defaults to
**Private**. The owner can also choose **Hybrid** or **Public**.
A name conflict leaves the field editable. **Cancel** returns to the list.

Code opens the default branch or the first available branch. Give the clone
URL a copy action with a selectable fallback. For an empty repository show
push instructions using the actual remote and a Refresh action. Otherwise
show the branch picker, copyable commit, path breadcrumbs and directory links.
Keep slashes in branch names separate from path separators. Show text with
line numbers. Explain binary files and size limits.

**Pull requests** lists linked titles, numbers, authors and branches.
Owners and writers can open a pull request between project branches.
Readers can still comment. When the project accepts outside contributions,
eligible contributors can [open a pull request from a fork](community.md).
Carry the selected branch into New pull request. Label the choices From and Into.
Include title and description. Keep input when correcting identical branches,
a missing branch or an empty comparison. Cancel returns to the list.

```text
Repositories / lab / relay                       alex   Sign out
Code    Pull requests
#42  Preserve retry headers
From fix/http   7bd10ef      →      Into main   38fa021
Changed files       Discussion
src/http.ts          │ src/http.ts                 Previous  Next
tests/http.ts        │ 41  41    const headers = …
                     │ 42      − return retry()
                     │     42  + return retry(headers)
```

Use a 248px file index beside the unified diff. Each link loads one patch.
Previous and Next follow that index. Show the comparison base separately
when it differs from the target tip. Discussion shows the description,
chronological comments and a labeled multiline field with Post comment.
Keep the draft in memory across the tabs. If the revision changes, offer
an explicit refresh and keep the draft for review. Never silently submit
it against new code. If the comparison becomes unavailable, keep Discussion
readable and disable posting until the comparison can be loaded. If the
repository itself becomes inaccessible, clear the private view and draft.

## Reviewing Actions policies

Repository members can open [Actions](actions.md#policy-and-approval-contract)
from the repository navigation or **Runs**. Owners can also follow **View
Actions policies** in **Automation settings**. The list at `/repos/{id}/actions`
shows the latest policy for each workflow path. Share the revision link at
`/repos/{id}/actions/{policyId}` to show someone exactly what was approved
or disabled. After following a link in **Version history**, use Back to
return to the same page of revisions.

## Visual direction

Carry the two line-number columns into the patch heading as fine tracks
ending at the old and new commit IDs. This ties a particular diff to its
revisions without taking space away from code. Use white #FFFFFF for the
reading surface over mist #E8EFF4, ink #172D40 for text and violet #4734BB
for the primary action and focus. Pair spruce #006346 and cranberry #A52844
with signs or words for additions, deletions and errors.

Use Space Grotesk semibold 26/32 for titles, IBM Plex Sans 15/22 for prose
and IBM Plex Mono 14/21 for code. Serve fonts locally. Lift the sticky file
heading with a shallow shadow. Below 760px, move the file index into a
disclosure above the patch. Wrap paths, stack branch labels and confine
horizontal scrolling to labeled code regions. Keep focus clear of sticky
elements. Disable the brief selection fade under reduced motion.

## Acceptance

- Compare the displayed file and revision with Git. Deny clipboard access
  and verify manual selection. Distinguish loading, empty, denied and failed
  states. On sign-out or lost access clear private content.
- Open a PR in either client and inspect it in the other. Delay one file
  request, switch files and confirm the late result cannot replace the
  selection. Exercise direct links, Back, Forward, refresh and retry.
- Prevent duplicate submission. Confirm a comment only after the server
  acknowledges it. Retry uncertain writes with the same request ID. Verify
  one stored comment after reload and retain rejected text.
- Check focus order and dismissal by keyboard, announced errors, long paths,
  320px width, 200% zoom and reduced motion. Inspect desktop and phone views.
