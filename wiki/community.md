# Shared contributions

A maintainer can invite questions and fixes without giving strangers write
access. Discussions are repository conversations. A pull request from a
fork publishes a specific commit and its ancestry into the upstream project.
Pushing another commit to the fork does nothing to the proposal until the
author explicitly shares it. The fork can stay private.

See the [shared examples](fixtures/community.json). R means /repos/{id},
D means R/discussions/{number}, P means R/pulls/{number} under /api/v1.
Numbers and IDs are positive canonical decimal strings in requests, at
most 18 digits, integers in JSON responses. Versions start at zero. Use
existing UTC timestamps, slugs, full lowercase SHA-1s and branch rules.
Unless marked optional, require all listed fields, exactly once. POSTs use
the existing JSON string-field convention and an additional request_id UUID.
All successes return 200. Keep the existing same-repository workflows intact.

## Participation

GET R/community returns {outside,version,visibility,visibility_version,
can_administer,can_post,can_propose}. Both versions are numbers. Missing
configuration means outside=false, version=0. Unrestricted owners set
POST R/community {outside,version} with "true" or "false". Check the
version even on a no-op (409 community_changed). Increase on changes
only. Return {ok:true}. Show the setting and its consequences under
Settings → Community. Warn about existing discussion and proposal history
on repository publication in both clients.

- Anyone who can read the repository can read visible topics, replies and
  published PRs. Authenticated members with can_collaborate can post
  discussions even on private projects. On a public project with outside
  enabled, unrestricted signed-in visitors can also post. No scoped visitor
  writes, anonymous writes, read-only token writes or dedicated credentials.
  A scoped writer with actual membership and can_collaborate can post
  discussions in the scoped repository. An ordinary scoped token can
  read only its own timeline entries in the scoped repository, intersected
  with current readability. Never derive posting rights from role alone.
- can_propose requires an unrestricted account, public upstream and outside
  enabled. Ownership of a direct fork is checked separately. Turning this off
  stops new proposals and updates. Already published history stays readable
  under current upstream permissions. A nonmember author can participate
  only on their own public fork PR while outside is on.
- Keep all ordinary Repo flags unchanged. Never extend member rights to a
  visitor. In particular no attachments, issue writes, workflow dispatch,
  votes, checks, advice, merge actions or generic thread rights by virtue of
  a contribution. No automated declaration path for fork submissions.
- Use the existing credential, CSRF, grant and scope checks. Authorize
  inside a short read snapshot for SQL-only reads and IMMEDIATE for writes,
  including before pagination. Recheck after Git reads, even on errors.
  A private interval invalidates a delayed public response. Check both
  repositories' visibility versions where relevant. On change discard the
  response, return current access denial or 409 visibility_changed.
- Use collaboration.submission, replay and record for new writes. Revalidate
  current authority first. An authorized exact replay returns the original
  receipt before checking mutable versions, state, quotas or tips. A different
  use of that key gives 409 request_id_conflict. For fork replay require
  current eligibility and ownership of the same fork. Use an independent
  internal UUID for Pull. Preserve the existing comment and thread replay
  families. Never store private draft material in a receipt or error.
- Standard errors include 400 invalid_input, 401 auth_required or
  invalid_credentials, 403 forbidden, 404 repository_not_found or not_found,
  413 limit_exceeded and 503 service_unavailable. When an otherwise eligible
  visitor or proposer finds outside disabled, return 409 community_closed.
  Invalid or missing source ownership or provenance gives 404 fork_not_found
  with no identifying detail. Check authentication and upstream access first.

## Discussions

GET R/discussions accepts optional category (general, ideas, qna), state
(open, closed), q (trimmed literal title substring, 1–100 characters, ASCII
case-insensitive), before (exclusive discussion number). Combine filters
before paging. Return {items,next}, newest number first, 25 at a time.
next is the last returned number only if more match, otherwise null.
Summary fields are number, category, title, author, created_at, state,
version, hidden, replies (count including hidden), answer_id (reply ID or
null). Search cannot match redacted text. Keep hidden rows as tombstones.

GET D returns the summary fields plus body, messages (all replies ordered
by increasing ID), can_reply, can_answer and can_moderate. A message has
{id,author,created_at,body,hidden}. Render plain text. Give replies stable
links and show an accepted answer link pointing to the original message.
Only Q&A can have an answer. Moderation is reversible. For hidden topics
return title and body null, messages=[], answer_id=null and no posting or
answer actions. For hidden replies return body=null. Even moderators see
tombstones with restore actions. Keep author, timestamp and count visible.
Hiding a selected reply or its topic clears the answer permanently. Restoring
a topic preserves individually hidden replies.

- POST R/discussions {category,title,body,visibility_version} returns
  {number}. POST D/replies {body,visibility_version} returns {id}. Bind
  the previewed target audience to both writes. Mismatch gives 409
  visibility_changed. Title is nonblank through 200 characters. Bodies are
  nonblank through 4,000. Limit to 1,000 topics per project and 100 replies
  per topic including hidden ones. At most 50 new posts including replies
  per actor per repository per rolling hour (413). Check in the transaction.
- POST D/answer {reply_id,version} sets or replaces one visible reply, or
  clears it with the empty string. A writer or topic author with current
  posting rights can answer open visible Q&A only. Unknown or foreign reply
  gives 404 not_found. POST D/state {state,version} closes or reopens a
  visible topic. POST D/moderate {reply_id,hidden,version} hides or restores
  a reply or, with empty reply_id, the topic. Use "true" or "false".
  Writers and owners can moderate and change state. A hidden topic permits
  only restoration. Closed topics still allow moderation.
- All three controls return {ok:true}. Check authority, syntax, then version
  (409 discussion_changed) before state or reply eligibility. Unavailable
  action, including replying to a hidden or closed topic, gives 409
  discussion_unavailable. A new topic starts open at version 0. Bump once
  per effective change, including a reply. Repeating an already satisfied
  control with matching version is a no-op.

## Proposing a change

GET R/fork-sources returns {items:[{id,name}]} for the caller's own ready
direct forks ordered by target ID, up to 1,000 (413 above). Require
can_propose. The immutable Fork.source must be this upstream. Fork.owner
and the ready target owner must both be the current actor. Never accept a
URL, arbitrary path, unrelated repository or a fork of a fork across a
missing direct edge. Use existing branch reads on each side.

GET R/fork-preview?source_id=ID&base=BRANCH&head=BRANCH returns the
fixture preview. On update add number=N. Resolve both branches separately,
including main into main. Validate common ancestry and a nonempty comparison,
enforcing existing file and decoding limits. Return 404 ref_not_found for
missing tips and 400 invalid_input for unrelated or empty comparisons.
The files array lists paths changed from the merge base, in Git order.
For updates require the same author, source ID, base and head names, open
PR and different submitted head (409 proposal_unavailable for closed,
merged or unchanged). Only the author gets this preview.

POST R/fork-pulls adds {title,body} to the publication fields below and
opens a PR. Apply existing PR title/body limits. POST P/fork-revisions
updates a published PR and takes only the publication fields. Both return
{number,generation,head_oid}. An update requires the original author.
Use 403 forbidden for a different author. The common publication fields are

```text
source_id upstream_name base head base_oid head_oid visibility_version
source_visibility_version generation confirm
```

Send generation "0" on creation, otherwise the current upstream lifecycle
generation. Require confirm="publish-history". Check versions for both
repositories, then expected generation and both exact tips (409
revision_changed) before taking the snapshot. The preview returns the upstream repository slug as
upstream_name. Bind it to the receipt. On first publication reject a
renamed upstream with 409 visibility_changed, including a rename between
preview and submission. An authorized exact retry can recover its receipt
after a rename. An accepted revision
survives later renames, credential expiry and loss of the source branch,
source access or Git storage. Protect the database fork association against
deletion. Do not add a repository deletion feature.
Its author, head branch name, full commit, **all reachable history** including
deleted files and merged ancestors, and commit metadata can become public
and remain available after closure, squash, update or a private fork push.
The changed-file list does not bound disclosure. Both clients must say this
before confirmation. No other fork refs, fork slug, private source ID or
current source visibility may appear in public responses, discovery, events
or logs.

Use author:branch as Pull.head and keep Pull.base unchanged. This is only
a label. Resolve the actual head from the immutable association, never by
splitting the label or searching the target's branches. List and projection
shapes stay unchanged. GET P adds a fork object on these PRs only, with
{branch,head_oid,ref,generation,ready,can_comment,can_update,source_id}.
fork.generation is the current lifecycle generation. The immutable ref
suffix is the generation when the revision was submitted. It is positive
and no greater than fork.generation. PR 42 reopened at generation 2
can still point at proposals/42/1. Updating from 2 publishes proposals/42/3.
The ref suffix must be canonical (1–18 digits, no leading zero). Use the
resulting generation, 1 on create or previous generation plus one on update.
An update preview always reports the current lifecycle generation.
source_id is non-null exactly when can_update. can_update requires the
eligible original author, valid source ownership, ready, open and can_comment.
can_comment covers collaborators plus the narrow author exception regardless
of lifecycle state or readiness. Anonymous readers have both flags false.
A pending import is visible as ready=false. Disable dependent actions and
return 503 service_unavailable on new dependent writes while pending.

For update preview and publication, validate the request envelope and
authenticate before upstream access checks. Require can_propose (403 for
scoped, 409 community_closed for private or disabled), find the PR (404
not_found, 409 proposal_unavailable for ordinary PRs), check authorship
(403 forbidden), then validate direct fork ownership (404 fork_not_found).
For POST check receipt replay now. Reject changed source identity, base or
head name with 400 invalid_input. Check supplied visibility versions, then
pending import on preview (503), then closed or merged (409
proposal_unavailable). A stale generation or moved pinned tip on POST gives
409 revision_changed before checking for unchanged content. Missing branches
on preview give 404 ref_not_found, on POST 409 revision_changed. An unchanged
submitted head gives 409 proposal_unavailable. Apply the same ordering on
creation without the PR-specific checks. Recheck under lock and before commit.
All comparison, patch, review, comment, advice, eligibility, and merge paths
must use the published ref and verify its expected OID. A missing or different
ref is unavailable, never an invitation to use a same-named branch.
Use the existing general comment, anchored thread, reply and thread state
routes. The author exception permits comments and thread replies/creation
on this PR, with the existing own-thread restriction on state. Recheck
the specific PR inside every transaction. Keep ordinary endpoints unchanged.

## Snapshot admission and recovery

1. Authorize and check replay before expensive work. Take both existing
   writer locks in numeric repository order with one shared 3 s acquisition
   deadline and a 10 s total Git budget. Reconcile pending receives, merge
   publications and prior imports before new writes. A preview is read-only
   and refuses unresolved writers. Pass lock descriptors to actual Git
   children, keep Git outside SQL, preserve the existing shutdown and timeout
   behavior. Never wait on either lock from inside a database transaction.
2. Resolve exact heads under the locks. Use the supervised Git adapter and
   only server-selected local paths. Build a self-contained non-thin
   pack-objects --stdout --revs pack from the single confirmed head, no
   other roots, no tags. Enforce 64 MiB packed input and output. Verify with
   index-pack --stdin --strict in an isolated temporary bare SHA-1 repository
   and check connectivity. Compare there with the public base available
   through a process-local read-only alternate after validating the pack.
   No shared object store, hooks, untrusted URLs or persisted alternates.
   Clean temporary files on errors. Keep them outside served repositories.
3. In one transaction after Git, revalidate both identities, rights,
   visibility generations, enabled setting, replay, PR generation and state.
   Enforce the ordinary PR cap and additionally at most 100 fork PRs per
   target, 10 per author per target, 20 revisions per PR and 1 GiB cumulative
   packed bytes per target, including retained submissions. Use 413 before
   any disclosure. Atomically record the PR or update, exact submitted
   commit, immutable unique ref, pack size, SHA-256 and the pending binary
   pack in SQLite, plus receipt and notices. One pending pack per target.
   This commit authorizes permanent publication. Before it, no private
   object can enter the upstream object store. After it, no source access
   or renewed consent is needed to finish that exact import.
4. Still under the target lock, verify the stored digest and import the
   exact pack with strict index-pack. Create the ref only if absent and
   read it back. Never overwrite a different value. Use
   refs/git-platform/proposals/{number}/{generation-at-submission}.
   Verify the expected commit, connectivity and lock state before clearing
   the pending bytes in SQL. Keep immutable metadata and previous refs.
   Completion may finish after an interrupted response. Return the original
   receipt on authorized replay even when pending. Surface incomplete
   materialization through GET P and 503 service_unavailable for dependent
   operations. Clients look up the PR after success, never claim a pending
   revision is ready, and never submit again with a fresh key on uncertainty.
5. At the shared writer reconciliation entry and in
   `manage.py reconcile_proposals REPO_ID`, finish an interrupted import
   under the same lock. Check stored digest, repair missing objects from
   that pack, accept an exact already-created ref after verification and
   finish idempotently. Wrong refs, unreadable evidence, abandoned Git
   locks or corrupt packs require operator repair. Preserve evidence, block
   further ref writes and distinguish a busy lock from failed verification.
   Never delete Git locks or report success from a matching name alone.
   Stop host and workers for backup. Restore SQL and repositories together,
   reconcile pending proposals and verify before reopening traffic.

Expose only the proposals subtree under the existing private namespace to
upload-pack using uploadpack.hideRefs=!refs/git-platform/proposals after
transfer.hideRefs=refs/git-platform. Never unhide it for receive-pack.
No proposal may create an upstream branch, tag, language estimate or push
signal. Creation emits the standard pull activity/notification and normal
pull.opened event. Revisions do not emit another opening. All project
readers can fetch previous revisions by their advertised refs.

An update atomically marks waiting merge attempts stale, then advances the
open lifecycle generation once and changes the published revision. A later
reopen advances generation without changing the stored source ref. A → B → A
must require new votes and checks. Preserve old decisions, threads, attempt
evidence and ordinary close/reopen behavior. Resolve the immutable ref for
merge admission, queue dispatch, final source verification and recovery.
Preserve the existing policy, independent review, CAS, merge and squash
rules. Never run a workflow on a fork PR, even manually or by rerun. Exclude
it at observation, admission and in SQL. A manual request gives 409
run_unavailable. Required runner checks remain unsatisfied. Explain that
blocker and suppress the Run control. Keep runner details member-only.
Visitors see only the general restriction. Ordinary CI after an actual merge
is unchanged.

## Persistence and compatibility

Use additive migration(s) beginning at 0013. Avoid rebuilding guarded
tables. Preflight the proposed namespace for collisions (including packed
refs and broken paths) before exposing it. Preserve existing merge evidence
and reject a collision with the affected repository IDs. On reversal refuse
to lose settings, receipts including no-ops, topics, replies or proposals.
Restore prior trigger definitions when reversal is safe.

Enforce identities, states, nonnegative versions, length limits, local
numbers, same-topic visible answer on Q&A only, author and repository
immutability, stable fork edge, unique append-only revision pins and
refs, digest, pending pack bounds and single completion in SQLite. Guard
REPLACE and deletion across unique keys. Extend the lifecycle transition
and initial_attempt guards from 0007 for valid fork updates and exact
published refs only. Block forged associations and cross-repository links.
Retain existing protection of authorship, activity and related rows.
Test direct SQL, upgrade from populated 0012 and clean and refused reversal.

Keep old inbox and activity shapes. Add GET /community-inbox with optional
before, authenticated ordinary accounts only, descending 25-row
{items,next} page. A durable personal timeline of contributions, without
unread state, contains only {id,repo_id,kind,number,actor,created_at}.
No titles, snippets or source identities. Deliver discussion (new topic)
to the owner, discussion_reply to owner and topic author, answer to the
selected reply author, fork_pull and fork_update to the upstream owner,
fork_comment to the fork PR author for each general comment, thread or
reply by someone else. Deduplicate per event and skip self. Create in the
write transaction. Suppress hidden topics/replies and their answer events.
Apply current repository readability and token scope before pagination.
Give each entry a link to the readable topic or PR. Preserve existing inbox
notifications.

Document all new operations in /schema. Use read for repository-visible
GETs, participant for the personal timeline and discussion creation, reply
and answer actions, owner for setting changes, push for moderation/state,
account for the picker, preview and both proposal writes. Participant is
a new v1 access descriptor for a signed-in ordinary principal within its
scope, subject to the operation-specific author, membership or outside
rules. Teach gp api to recognize it and reject anonymous requests. Keep
existing PR comment descriptors for the ordinary collaborator route and
document the narrow author exception. Keep all new writes out of generic gp api.
All new GETs are JSON and eligible for generic reads, with no mutations.
If /community returns 404 not_found, keep reviews, settings and notices
usable. Guests see a sign-in return link on public
projects with outside enabled. Preserve existing main → main rejection
within a single repository.

## CLI

Use existing global flags, account selection, exit codes, terminal safety,
exact JSON, request IDs and human retry instructions. All writes support
--request-id UUID. Reads of visible repository data support --anonymous.
Every flag below takes a value unless it is an explicit confirmation.

```text
gp community show ID
gp community set ID --outside true|false --version V
gp community inbox [--before ID]
gp discussion list ID [--category CATEGORY] [--state STATE] [--q TEXT] [--before N]
gp discussion show ID N
gp discussion create ID --category CATEGORY --title TITLE --body TEXT --visibility-version V
gp discussion reply ID N --body TEXT --visibility-version V
gp discussion answer ID N REPLY --version V
gp discussion unanswer ID N --version V
gp discussion close|reopen ID N --version V
gp discussion hide|restore ID N [--reply REPLY] --version V
gp pr sources ID
gp pr preview-fork ID --source ID --base BRANCH --head BRANCH [--number N]
gp pr create-fork ID --title TITLE --body TEXT PUBLICATION_FLAGS
gp pr update-fork ID N --generation G PUBLICATION_FLAGS
```

PUBLICATION_FLAGS are --upstream-name NAME --source ID --base BRANCH --head BRANCH
--base-oid OID --head-oid OID --visibility-version V
--source-visibility-version V --confirm-publish-history. Set generation
to "0" for creation. Human preview includes the full disclosure, IDs,
branches, versions, generation, files and publication flags. Before writing,
print the disclosure, upstream ID, branch names, pins and UUID to stderr
even in JSON mode. Keep raw success receipts under --json. Explain
conflicts, unavailable features and next commands in human mode.
Validate all response shapes, cross-field limits, pins and cursors.

Extend gp pr checkout to fetch the exact advertised proposal ref from the
target in the existing isolated staged checkout. Validate the literal
namespace, exact PR number and submission suffix in 1..fork.generation,
check the fetched commit, reread PR detail to verify ready, ref, generation
and OID, and recheck the repository URL before atomic publication.
Use detached HEAD and the existing result shape. No fallback to a branch,
no source credentials and no checkout when the fork label lacks metadata.

## Web

- Add Discussions to the repository navigation and More menu. Keep existing
  PR Discussion separate. Support /repos/{id}/discussions, /new and /{number}
  under it, with login returns, list filters and before in the URL. Focus
  #reply-ID on navigation. Offer General, Ideas and Q&A, plain text,
  answer replacement/clear, close/reopen and hide/restore as authorized.
  Show the current audience on create and reply and require renewed review
  on audience changes. Add a Community view from Notifications with links
  and paging, separate from read/done. Keep other tabs usable if the
  community route is missing.
- From the fork offer Propose upstream. From upstream Pull requests offer
  Open from a fork. Use /repos/{id}/pulls/new?fork=1 with a private picker
  and optional navigation state. Carry the selected branch, avoid private
  source IDs and names in URLs, and link to Fork if needed. Select both
  branches independently. Show named upstream, audience, exact copyable
  pins, changed paths and full disclosure before explicit checkbox and
  Publish revision and open pull request. Offer Update from fork on the
  eligible PR with old and new IDs and fresh confirmation. Never include
  fork creation in the automated declaration form.
- Show the fork label, ready or pending, checkout command when ready, and
  contributor-specific comment controls. Refresh files, review, draft
  anchors and history after updates. Preserve outdated threads and require
  explicit draft reassignment. Pause actions on recheck. Clear confirmation
  on changed inputs, revision, actor, policy or audience. Preserve exact
  retries after uncertain errors. Retain drafts after recoverable errors,
  clear private data on confirmed denial, suppress stale in-flight replies
  and scope source failures to the picker. Use standard leave guards,
  accessible focus, live status, keyboard operation and mobile wrapping.
