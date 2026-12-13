# Issues, line discussions and notifications

Someone investigating a regression can search a branch for an example,
file an issue and link it to the fix. A reviewer can discuss a particular
line from either client and find replies in an inbox. An old comment still
shows what it referred to after the code changes.

The [API](contract.md) and [web client](frontend.md) use the same
[access rules](identity.md#access-decisions). Git stores the code.
SQLite stores issues, links, threads, replies, receipts and inbox entries.
See the [worked examples](fixtures/collaboration.json).

## Shared rules

Paths below are relative to /api/v1. R means /repos/{id}, P means
R/pulls/{number}, I means R/issues/{number}, T means P/threads/{thread}.
Every POST described here includes a request_id UUID in addition to the listed fields.
All request fields are strings, including line and target numbers (positive
decimal). IDs, line and issue/PR numbers in responses are positive JSON
integers. Dates are UTC ISO 8601. Lists are {items:[...]} unless specified.
Authored means {author,created_at,body}. Message adds id to Authored.

Guests can read issues and line discussions in public projects. Private
projects require membership. A signed-in user without access gets
404 repository_not_found. A missing item within a visible project gives
404 not_found. Check access before every lookup and replay.

Readers, writers and owners can file issues, comment, start threads and
manage their own inbox. Read-only tokens cannot write. Writers and owners
can also change issue state and relationships. A thread's author, a writer
or the owner can resolve and reopen it. See the [fork author exception](community.md#participation)
for contributors discussing their own proposals.

Serialize SQL writes under IMMEDIATE. Use per-user UUID uniqueness for
new writes (one shared namespace across these new endpoints). Store the
operation, target and exact payload or its digest and immutable response
in a receipt. Retry returns the original response without applying changes
again, even after another transition. Mismatch gives request_id_conflict.
Recheck replay under lock. Validate new anchors outside the lock using
captured tips and recheck replay on failure like general comments.
State and relationship writes return {ok:true}, including a no-op, then
clients refresh. Never retry a changed action with its old key.

Require nonblank 1–200 character titles. New bodies allow 4,000 code
points, nonblank except issue descriptions. Limit each repo to 1,000
issues, each issue to 100 comments and each PR to 100 thread messages
including roots and replies. Prevent writes beyond caps with 413. Keep
the existing comment stream separate. Limit thread paths to 1,024 UTF-8
bytes and stored line excerpts to 1,000 characters. Reject longer anchors
with 413. List and detail responses must fit the CLI's 8 MiB read budget.

## Issues

- GET R/issues returns issue summaries by descending number. A summary
  is {number,title,author,created_at,state,parent}, state open or closed,
  parent an issue number or null. POST R/issues {title,body} returns a
  summary. Allocate independent numbers per repo, separate from PRs.
- GET I returns the summary plus {body,comments:Message[],children,blocks,
  blocked_by,pulls}. All four link arrays are ascending numbers. GET P/issues
  returns linked issue summaries by descending number. All discussion
  messages and thread roots are oldest first.
- POST I/comments {body} returns Message. POST I/state {state} sets open
  or closed. Closure never cascades. Blocking links are advisory.
- POST I/links {kind,target,action} uses kind parent, blocks or pull,
  action add or remove. I blocks target, I is a child of target or I
  relates to target PR. Both endpoints must exist in this repo. Store each
  edge once, enforce uniqueness and reject self-links. Under the same
  transaction reject cycles within each issue graph, or a different second
  parent, with 409 relationship_conflict. Remove only the specified edge.
  Links can be changed after closure.

Use /repos/{id}/issues, /issues/new and /issues/{number} under the same
repo. Add Issues beside Code and Pull requests. Provide Open/Closed/All and
Top level/All levels filters with URL state. Default to Open and All levels.
Offer a target picker by title or number. Display reciprocal links and
link back from PR discussion. Keep explanatory text and action labels
specific to the direction of the link. Hide unavailable management actions.

## Line review

- GET P/threads returns thread roots including replies. A thread is Message
  plus {base_oid,head_oid,merge_base_oid,path,side,line,excerpt,state,
  replies:Message[]}. State is open or resolved. POST P/threads with
  {path,side,line,base_oid,head_oid,body} returns the new thread.
- Validate the actual unified text patch from the existing patch endpoint.
  Side old counts context and deletions from the merge base. Side new counts
  context and additions from the source. Store the exact line excluding
  its diff marker and LF. Metadata, hunk headers, no-newline markers,
  nonexistent lines and nontext patches are invalid_input. Preserve existing
  freshness and path errors first.
- POST T/replies {body} returns Message. POST T/state {state} sets open or
  resolved. Replies and state changes are allowed on historical and resolved
  threads without requiring Git. Replies never reopen a thread.

Offer a keyboard and touch accessible line action from Changed files, with
an explicit side, line and code preview. Avoid a tab stop per line. Show
anchored discussions at the patch and link to ?tab=discussion&thread={id}.
In Discussion show author, excerpt, location, revision, replies and actions.
Compare both tips with the loaded comparison. Mark old threads Outdated
and never move an anchor automatically. If comparison failed, show the
original context without claiming it is current. Link to the current file
when still changed. Reject a stale new draft until the author reselects a
line. A pending retry retains its original anchor and payload.

## Code search

GET R/search?ref=&q= returns {oid,items:[{path,line,text}]}. Search one
captured branch tip with bounded Git grep, fixed string, case sensitive,
single line, 1–200 code points, no blank query or CR/LF. Use -e for the
pattern, NUL-delimited paths and Git's binary exclusion. One result per
matching line, in Git order, without LF. No match gives an empty array.
Missing ref gives ref_not_found. Reject unsupported UTF-8 matches explicitly.
Return 413 for more than 200 matches or more than 512 KiB of raw grep
output. Distinguish failure from no matches.

Use /repos/{id}/search?ref=&q= with a branch picker and editable query.
Link results to Code with view=blob, ref, path, line and oid. Scroll to and
highlight the line only when the returned tip matches. Otherwise explain
that the branch moved and offer to repeat the search. Preserve Back and
Forward, clear stale results on query changes and ignore late responses.
Carry the query into the link so the user can rerun it. If the path is
missing, refresh the branch list before comparing the search OID. Report
a deleted branch even when the last branch vanished. If the blob exceeds
the preview limit or is unsupported, show the reason and a return link
to the matching excerpt, path, line and revision. Never embed source in
the URL. A repeated search at a new tip must say when results have changed.

## Inbox

In the same SQL transaction as each new issue, PR, issue comment, general
PR comment, thread or reply, notify the repository owner and the issue or
PR author, plus the thread starter for replies. Deduplicate, exclude the
actor, require access at delivery. No other events or historical backfill.
Each new event starts in inbox. A later event never changes an older row.

- GET /notifications?state=inbox or state=done with optional before (an
  exclusive id) returns {items:Notice[],next:number|null}, newest ID first,
  up to 50. Next is the last returned ID only when more remain. Filter by
  recipient and current access before paging. Notice is {id,repo_id,owner,
  repo,kind,number,title,thread_id,actor,created_at,state}. Repo is the
  repository name. Kind is issue, issue_comment, pull, comment, thread or
  reply. Number identifies the issue or PR. Thread_id is null except on
  thread or reply events.
- POST /notifications/{id}/state {state} sets inbox or done for the current
  recipient only. Unknown, inaccessible or another recipient's row returns
  404 not_found even on replay. Refresh on denial to remove stale rows.

Add /notifications to the account header. Provide Inbox and Done links,
paging, explicit Done and Restore actions and links to the specific issue,
PR discussion or thread. Reading never marks done. Use plain links, visible
focus, wrapping labels and stacked forms at 320px. Keep private drafts in
memory through recoverable errors, protect unsent work on navigation,
and clear private data on sign-out or loss of access.

## Terminal

Preserve --json and human-readable output, nonzero errors and no redirects.
R, N and T below are positional integer IDs (repository, local number,
thread). Every write accepts --request-id and emits the chosen UUID to
stderr before sending. Use --body for all new message bodies.

- issue list R [--state open|closed|all] [--top-level] defaults to all,
  issue create R --title TITLE [--body BODY], issue show R N,
  issue comment R N --body BODY, issue close R N, issue reopen R N,
  issue link R N parent|blocks|pull TARGET and issue unlink with same args.
- pr issues R N, pr threads R N, pr thread R N --path PATH --side old|new
  --line LINE --base-oid OID --head-oid OID --body BODY, pr reply R N T
  --body BODY, pr resolve R N T, pr reopen-thread R N T.
- search R --ref REF --query TEXT, notifications list [--state inbox|done]
  [--before ID] default inbox, notifications done ID, notifications restore ID.

## Cross-client details

Use the [fixtures](fixtures/collaboration.json) with [the sample patch](fixtures/change.diff).
The cursor example illustrates the boundary with a shortened page. Error
detail wording is illustrative. Use the code for recovery. On a search
413, both clients must ask the user to narrow the query. Do not show an
empty result. For Code, split the rendered text at the selected line to
create a real highlight and scroll target without a DOM element per line.
The CLI lists all states by default so scripts can see closed issues. The
website defaults to open work with an explicit filter to see closed issues.

The website and `gp issue list` request the full issue list and filter it
locally. API callers can also [page through issues and select fields](tooling.md#api-access-from-scripts)
with before, limit and fields. The website uses ?state=open|closed|all&level=top|all. CLI JSON
returns the filtered items envelope. GET /notifications requires state.
Omit before on the first page. Empty, duplicate, unknown or malformed
parameters give 400 invalid_input. Use 1–18 digits for positive decimal
IDs with no leading zeroes. Invalid UTF-8 in a matching path or line gives
400 invalid_input. Blank diff lines can have an empty string excerpt.

An issue cannot be its own parent or blocker (409 relationship_conflict).
A same-number pull request is independent. Unknown targets give 404
not_found even on removal. Removing an absent edge between existing nodes
succeeds. Remove inverse links through the child or blocker's endpoint.

Keep line drafts and attempts above Files, which unmounts on stale tips.
Bind each uncertain submission to its exact endpoint and payload. Retry it
only as an explicit action. Never send it to a new target. For new writes,
clear the locked attempt on definitive forbidden or not_found and refresh
the affected permissions or list. Keep text for recoverable errors while
the user still has read access. Preserve an uncertain attempt across CSRF
failure. Never expose draft text or an old receipt after access loss.
