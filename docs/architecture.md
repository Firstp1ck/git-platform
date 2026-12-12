# Private Git hosting and review

Run one web application on a trusted Linux machine, bound to 127.0.0.1.
A contributor can push a branch, open a pull request, inspect its changes
and discuss it from the website or the CLI. Standard Git handles the wire
protocol. The first release ends at review. Merging stays in Git.

[Reports 1, 13, 24 and 28](github-research/research-evidence.md) describe
incomplete diffs, unstable navigation and gaps in CLI review. [Discussions
S03, S06 and S20](github-research/github-praise-research.md) explain why
people value terminal workflows. These observations motivate the shared
[API](contract.md) and [file-by-file review](frontend.md). They give us
neither a workload estimate nor a performance benchmark.

## What runs where

Use Django with a versioned JSON API and a React and TypeScript client.
Serve the built website and API on the same origin. A Python CLI calls that
API over HTTP. Follow the [template assessment](github-research/template-fit.md)
for controls, API conventions and tests. Leave desktop lifecycle and employee
accounts out. Use SQLite with short transactions for this local release.
Revisit PostgreSQL before sharing the server across hosts or when concurrent
writes exceed what the local tests establish.

| Owner | Data and responsibilities |
| --- | --- |
| Accounts | A local operator creates users, issues and revokes tokens, and grants or removes access. No open registration or seeded password. |
| Repositories | SQL owns unique owner/name pairs, immutable IDs, provisioning state and grants. Only ready repositories are visible. |
| Git adapter | A bare repository outside the web root owns objects and refs. Use only server-assigned IDs for disk paths. |
| Reviews | SQL owns numbered pull requests, branch names, authors and revision-bound comments. Enforce relationships and uniqueness in the database. |
| Issues | SQL owns issue numbers, parent links, directed blocking links and references to pull requests. Serialize cycle checks with changes to the graph. |
| Line discussions | Validate an anchor against Git's patch. Keep the original excerpt, side, line and commit IDs in SQL so replies survive branch deletion. |
| Inbox | Insert a separate notice per eligible recipient in the same transaction as the new message. Check current grants before paging or changing state. |

The [collaboration contract](collaboration.md) extends the first release.
New collaboration writes store an immutable receipt with the actor, request
ID, target, payload digest and original result. Replaying a close request
after someone reopens the issue returns the original acknowledgement and
leaves the issue open. The original pull request and general comment
endpoints retain their existing request IDs and response formats.

An existing forge would save work on hosting and administration. Build the
small review application here to control how web and CLI review revisions
and errors agree. Delegate transport to [Git's HTTP backend](https://git-scm.com/docs/git-http-backend).
Keeping a second forge database in sync would add a second owner for grants.
Revisit that choice if production hosting becomes the main goal.

## One change from push to review

1. Alice creates a repository. Reserve its ID and name before initializing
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
5. The operator removes Bob's only grant. His next web, API and Git requests
   lose access. In-flight requests and copies already cloned are outside this
   guarantee.

## Operational limits

Require same-origin sessions and CSRF protection for browser writes. Use
revocable, high-entropy tokens for API and Git, storing only a digest. Scope
tokens to the authenticated user's current grants. Keep them out of URLs,
logs and client storage. Restrict hosts, avoid cross-origin access, serve
private data without caching and render repository content as text.

Use bounded Git calls, explicit argument arrays, a controlled environment,
timeouts and output limits. Never execute a submitted checkout. Reject
unsupported sizes and formats visibly. Keep diagnostics free of source and
credentials. Stop the service before backing up or restoring the database,
keys and repositories together. Verify refs, membership and comments on an
isolated restore.

Plain HTTP is for loopback only. Remote deployment needs a separate design
for TLS, operational hardening and capacity. The [identity proposal](identity.md)
describes the next access changes. Current search covers one branch and
reads directly from Git without an index.
