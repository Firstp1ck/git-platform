# Git hosting and review

Git Platform runs on one Linux host. A contributor can push a branch,
open a pull request, inspect its changes and discuss it on the website
or from the CLI. The owner chooses **Private**, **Hybrid** or **Public**
when creating the repository. **Private** is the default.

[Reports 1, 13, 24 and 28](github-research/research-evidence.md) describe
incomplete diffs, unstable navigation and gaps in CLI review. [Discussions
S03, S06 and S20](github-research/github-praise-research.md) explain why
people value terminal workflows. These observations motivate the shared
[API](contract.md) and [file-by-file review](frontend.md). They give us
neither a workload estimate nor a performance benchmark.

## What runs where

Django serves the React client and the versioned JSON API on the same
origin. The Python CLI calls the API over loopback HTTP or an
[explicit HTTPS origin](identity.md#operator-checklist). SQLite stores
accounts and project records. Git stores the contents and history of
each repository.

| Owner | Data and responsibilities |
| --- | --- |
| Accounts | An operator creates users and issues account tokens. Users manage scoped tokens and recovery codes after confirming their password. |
| Repositories | SQL owns unique owner/name pairs, immutable IDs, provisioning state, visibility, grants, teams, requests and audit history. Only ready repositories are visible. |
| Git adapter | A bare repository outside the web root owns objects and refs. Use only server-assigned IDs for disk paths. |
| Reviews | SQL owns numbered pull requests, branch names, authors and revision-bound comments, lifecycle, decisions and checks. Enforce relationships and uniqueness in the database. |
| Issues | SQL owns issue numbers, parent links, directed blocking links and references to pull requests. Serialize cycle checks with changes to the graph. |
| Line discussions | Validate an anchor against Git's patch. Keep the original excerpt, side, line and commit IDs in SQL so replies survive branch deletion. |
| Repository discussions | Store questions, replies, accepted answers and moderation state together. Check repository visibility before listing personal events. |
| Inbox | Insert a separate notice per eligible recipient in the same transaction as the new message. Check current grants before paging or changing state. |
| Discovery | Derive activity from authored issues and reviews. Filter profiles, activity, stars and fork links using the viewer's current access. |
| Projects | Each board belongs to one repository. Cards point to real issues and pull requests there and retain their column when an issue closes. |

The [collaboration contract](collaboration.md) covers issues, line
threads and notifications. Each write stores an immutable receipt with
the actor, request ID, target, payload digest and original result.
Replaying a close request after someone reopens the issue returns the
original acknowledgement and leaves the issue open.
The original pull request and general comment
endpoints retain their existing request IDs and response formats.

The [access rules](identity.md) distinguish the right to read a public
repository from membership. Take the strongest direct or team role, then
apply any token restrictions. A scoped token needs current membership even
when the repository is public. Recheck the credential and permission in
the transaction that writes or replays a result. Keep the inbox limited
to current members. Account recovery consumes the code, changes the
password and revokes the user's tokens in one transaction.

The browser and CLI send review requests to the same API. Django checks
each request against the same grants, including Git requests that it
passes to [Git's HTTP backend](https://git-scm.com/docs/git-http-backend).

## One change from push to review

1. Alice creates a private repository. Reserve its ID and name before initializing
   the bare repository with default branch main. Expose it only after success.
   A retry may finish pending initialization without replacing existing data.
2. Alice pushes main and fix/http. Authenticate Git discovery and every
   subsequent RPC separately. Allow only smart HTTP routes. Map the exact
   requested service to read or write permission before invoking Git. On an
   uncertain push, inspect the remote refs before trying again.
3. Alice opens a pull request. Bob has read access and can comment.
   He views the pull request and sees a diff from
   the common ancestor to the source tip. Pin requests to the displayed
   revision. If the source or target moves, ask him to refresh. A comment
   already saved retains the reviewed IDs. No promise of indefinite access
   to old Git objects.
4. If the response to a comment is lost, Bob can submit the same request ID
   to retrieve the original result. Check access before replay. Check replay
   before freshness so a later push cannot hide a successful submission.
5. Alice removes Bob's only grant. His next web, API and Git requests
   lose access. In-flight requests and copies already cloned are outside this
   guarantee.

## Private work and mirrors

In a [Hybrid repository](hybrid-guide.md), the public clone URL always
serves the public Git history. Each private space has its own Git store,
URL and access list. Invited contributors use the space URL to fetch
private changes. When a [publication rule](private-spaces.md) matches,
the gateway copies the selected files into a new commit on a public
review branch. The original commit stays in the space.

A [mirror](mirrors.md) copies selected Git branches and tags in one
direction. A Hybrid project can push its public history to another server.
It cannot pull from a mirror or mirror a private space. For an existing
destination, **Preserve** stops the sync if it would delete a branch or
rewrite history. **Exact** requires a new, empty destination.

## Operational limits

Require same-origin sessions and CSRF protection for browser writes. Use
revocable, high-entropy tokens for API and Git, storing only a digest. Scope
tokens to the authenticated user's current grants. Keep them out of URLs,
logs and client storage. Restrict hosts, avoid cross-origin access, serve
private data without caching and render repository content as text.

Use bounded Git calls, explicit argument arrays, a controlled environment,
timeouts and output limits. The web server never runs project code.
If an operator enables [workflow execution](automation.md#execution-and-recovery),
a separate worker exports the pinned revision and runs each step inside
a Linux sandbox with read-only source and no network access. Reject
unsupported sizes and formats visibly. Keep diagnostics free of source and
credentials. Stop the service before backing up or restoring the database,
keys and repositories together. Verify refs, membership and comments on an
isolated restore.

Plain HTTP is for loopback only. Remote access requires the
[HTTPS proxy configuration](identity.md#operator-checklist). Verify
operational hardening and capacity separately for each deployment.

## Repository names, copies and search

The [discovery contract](discovery.md) keeps one namespace per owner.
Renaming reserves an alias pointing directly to the repository ID.
Git resolves both old and new names in place. The on-disk path stays
the same. Pending copies reserve names but remain invisible to Git.

Forking reserves a target and request ID before copying. Only captured
branches and tags enter the new bare repository. A per-target lock
serializes copying, publication and cancellation. Verify objects and
refs outside the SQL transaction. Recheck credentials and the source's
visibility version before publishing the directory and marking it ready.
After an interruption, retry or cancel only data whose ownership the
server can establish. The owner can recover a pending request from Account.

Search reads Git directly. Capture the readable repositories, visibility
versions and branch tips, then run bounded searches against those tips.
Check permissions and versions again before returning results. A public
repository may have held private commits during the scan, even if the
current branch and visibility look unchanged. In that case discard the
page and ask the caller to retry.

## Personal discovery

[Repositories, Stars, Feed and the switcher](personal-discovery.md)
read from SQLite. A push records the time and a digest of the branch
and tag refs before Git starts. Under the same writer lock, the host
compares refs after Git stops. If the host exits first, the next writer
or an operator can finish the comparison. A late comparison keeps the
original observation time so it cannot displace a newer discussion.

Language counts come from file names at a single branch tip. A pending
write hides the estimate until the host knows whether the tip changed.
An incomplete scan leaves the languages unknown. Feed uses only public
projects, including for the signed-in user's own language preferences.

One version covers a person's entire ordered pin list. A save updates
that version with the requested repository IDs. A SQLite trigger replaces
the pins and clears the temporary IDs in the same statement. Deleting
a pin outside a replacement advances the version too. For example,
making a project private removes it from every profile and invalidates
any open editor that could otherwise restore it.

## Publishing from a fork

The [community contract](community.md) separates a private working copy
from a public submission. The author confirms the specific upstream and
source revisions. The host locks both repositories in ID order and checks
the selected history in an isolated Git repository. Before any object
enters the upstream repository, SQLite commits the exact pack, digest,
submission metadata and retry receipt together.

The host imports the pack into the upstream repository and verifies the
immutable proposal ref before marking the revision ready. After a crash,
the saved pack lets the operator complete that same submission even if
the source branch has disappeared. Reopening a PR advances its review
generation without publishing another revision. An explicit update
advances the generation and publishes a new ref. Earlier revisions stay
fetchable by readers of the upstream project.

## Publishing a reviewed change

The [review and merge contract](landing.md) binds an attempt to a pull
request, its generation, two named refs and their commit IDs. A per-repository
file lock serializes pushes, decisions, policy edits and publication across
server processes and operator commands. A surviving Git writer inherits
the lock. All aliases use the same repository ID.

A queue entry holds a reference to the original credential. At dispatch
the service rechecks it, the current grants, the votes and the branch
rules. It computes the candidate in Git outside the SQL transaction.
The final authorization check and the durable publication intent share
one transaction. Git then compares the target, verifies the source and
writes the new target and both evidence refs together.

SQLite and Git can disagree after a crash. Reconciliation reads the refs
and commit headers before completing the SQL record. A missing response
can be retried with the same request ID. An ambiguous ref update blocks
publication until an operator resolves it. The original source remains
available for verification even after a squash and branch deletion.

## Distributing files and releases

[Distribution](distribution.md) keeps two identities for a published
tag. The raw Git object ID detects a replaced annotation even if it
still points to the same commit. The peeled commit identifies the
source the author reviewed. The release links back to a live tag only
while its name and raw ID match. Moving or deleting a tag leaves the
release, recorded source and downloads intact. Forks copy Git tags
without copying publications or attached files.

SQLite stores metadata separately from the bytes so listing files
does not load their contents. One transaction creates the file,
its parent relationship and the retry receipt. For publications it
also checks the audience and records the audit event. The server
checks the supplied size and digest before admitting an upload. Both
clients verify downloads before exposing the file. An operator can
withdraw a file offline. The metadata and receipt survive withdrawal,
so replaying an upload cannot put the bytes back.

Release assets and packages follow current repository visibility.
Discussion attachments need current membership even on public issues
and pull requests. Package tokens work only on the named repository's
package routes and cannot outlive the issuer's access. Account recovery
revokes them together with ordinary access tokens.

## Running checks and delivering events

A [workflow run](runs.md) records its source revision, workflow version
and authority at admission. A separate operator process checks them
again before execution. Each step needs a one-use permit after the
worker records the sandbox identity. Recovery checks that identity
before removing a workspace. Logs and results become readable together
after cleanup and a final permission check. A required check follows
the latest eligible run for that revision.

[Event subscriptions](integrations.md) link an owner's approval to a
specific destination and repository visibility version. The same SQL
transaction that records an event queues its deliveries. A run or merge
admitted under an earlier visibility version cannot publish a completion
to a new audience. A separate worker commits each attempt before sending
and saves its result afterward. If the worker dies between those writes,
the receiver can recognize a retry by its unchanged delivery UUID.

Declared automated issues and pull requests start on hold by default.
Approval checks the sponsor's authority and any proposed branch tips
again. Publication creates the issue or pull request, links its tool
attribution and saves the moderation receipt together. These openings
do not trigger outbound deliveries, which prevents a receiver from
starting a loop by submitting another declared contribution.
