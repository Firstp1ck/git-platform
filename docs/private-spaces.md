# Private spaces in public projects

**Design for discussion.** A project can have several independent private
audiences. The public project and its existing roles continue to work as
before. A space contains only material intended for everyone on its list.
The [implementation plan](../plans/planned/private-spaces.md) records the
user workflows and the questions for the council.

## What the lock means

The host restricts access to authorized accounts, including the owner.
It cannot recall a download, a clone or a screenshot. An authorized person
can disclose what they have read. Server operators and anyone with full
backup access are trusted. The lock does not promise end-to-end encryption
or protect against a compromised server. Never store production credentials
in source control.

An active account outside the audience, even a project writer, must get
the same public data it would receive if the space didn't exist. A private
URL conveys no authority. Opening it while signed out should offer sign-in
without displaying private names. After login an inaccessible space and an
unknown one give the same response. An eligible user with insufficient
rights inside a space can see the action they cannot take.

## Access proposal

| Role | Rights in one space |
| --- | --- |
| Owner | Always listed. Creates spaces, appoints co-maintainers, manages membership, archives and authorizes public release. |
| Manager | Manages this audience and its work. Can invite reviewers and contributors, but cannot grant management or publish publicly. |
| Contributor | Uploads, edits branches and proposes changes. Can review someone else's work. |
| Reviewer | Reads all space content, downloads, clones, comments and reviews. |
| Viewer | Reads all space content, downloads and clones. |

A co-maintainer is a current project writer explicitly delegated by the
owner. Delegation allows creating new spaces and managing ones they create
or are assigned. It grants no visibility into other spaces. Losing the
writer role or delegation removes derived management access, including
on spaces they created. Preserve only separately authorized lower rights.
An owner can always see and recover their spaces.

Use a named active account as the basic grant. A team can select a set of
people for review. Show the actual list and check its version on save.
Record the source of each selected seat. Removing someone from the team
removes that seat transactionally. Adding them back, or adding a new team
member, requires a fresh invitation to see existing history. Show all
remaining access paths when removing one. Offer a single **Remove all
access to this space** action that removes all direct and team seats.
Never add a person to a project team as a side effect of an invitation.

Review two sensitive cases with the council. A maintainer removing a
project member needs to know about independent space grants. A switch to
a private project should suspend access for people who lose project
readability, with no automatic restoration on republication. One option
is to suspend all non-owner grants on any visibility change until the
owner confirms the new list. This trades a wider interruption for a
simpler recovery rule. Revocations and grants must cover web, CLI, Git,
downloads and outstanding retries together.

Use authenticated sessions with CSRF protection or unrestricted account
credentials for the management API. Require a fresh account check for
audience expansion and publication. No parent-scoped token gains private
access. Prefer separate revocable credentials bound to one space and a
read or write cap for Git. A valid credential still needs current rights.
Bind it to its grant lifetime so reinstating a user cannot revive a token.
Keep the private remote and saved credentials distinct from the public
remote, including when both use the same host. Verify actual credential
selection with two accounts and Git helpers before settling the CLI.

## One project on screen, separate data underneath

[Git's namespace documentation](https://git-scm.com/docs/gitnamespaces#_security)
recommends separate repositories for private data. A branch name selects
a commit. Anyone reading that commit can read its tree and its ancestors.
Hiding names, filtering the browser and using a sparse checkout cannot
provide the required separation.

| Option | Consequence |
| --- | --- |
| Hide refs or paths in the public Git store | Public and private operations still share objects. Reject as a confidentiality boundary. |
| Use ordinary private forks and existing access grants | Reuses review features, but a fork can be published and its owner can share complete ancestry upstream. Existing readers also see all its attachments. |
| Separate Git store per audience, bound to the project | Each audience can use normal Git with a distinct URL and checkout. Duplication, quotas and recovery cost more. Recommended for council review. |

Use the same host, SQLite database, Git supervisor and clients. Keep
private data behind one server-side access check. Resolve opaque space IDs
under the requested parent and never accept a filesystem path or remote URL.
A private space must be unrepresentable as an ordinary public fork source.
Prefer dedicated space records and storage outside the ordinary repository
root. A normal repository with a hidden flag risks accidental inclusion in
old queries, command-line tooling and older server versions. Compare the
cost of separate private PR tables with sharing review logic over explicit
storage and authorization inputs. Never duplicate the merge engine just
to change its source selector.

- Provision on demand. A one-off upload needs no Git store. For a private
  branch, seed only a chosen readable public revision and its ancestors,
  with pinned source and audience. Revalidate after Git work. Never
  introduce alternates, object pools, hard links, linked worktrees or a
  public push remote into a private clone. Work in fresh client directories.
- Scope branches, PR numbers, reviewers, comments, attachments, receipts,
  file bytes, quotas and audit events to their space. Enforce same-space
  relationships in SQL. A private PR compares branches in that space.
  Bind approvals to both tips and generation. A private merge updates only
  the private target. The more common public workflow must remain unchanged.
- Reuse the 16 MiB verified binary transfer and checksum rules. Require
  authorization on every metadata, content and preview read. Use a private
  download URL, attachment disposition and no shared caching. Bind writes
  to recipient version, exact bytes, actor, target and UUID. Limit storage,
  creation, history and concurrency before admission. Count additional
  copies. Set limits from measured behavior and avoid reporting a private
  usage breakdown to public project members.
- Keep sensitive content out of public IDs and numbering gaps, names,
  counts, activity order, search, feed, notifications, badges, logs,
  events, Git discovery, tags, archives, forks and backups offered to
  project users. Use a separate authorized audit history. No inherited
  runners, review agents, analytics, webhooks, package or release routes.
  Do not prefetch or persist sensitive content in local browser storage.
  Use opaque links and suppress referrer disclosure. Clear private views,
  download URLs and cached state on account change or confirmed denial.
- Keep public and private forms visually distinct. Show the destination
  and audience next to the action, including keyboard and mobile views.
  Preserve a draft through temporary checks, invalidate stale confirmations,
  and never move a failed private draft to the public composer. A pasted
  public link to a private item must not render a private title or preview.

## Changes in flight

Serialize audience edits and Git writes with the space's writer lock.
Never hold the SQLite writer lock while waiting on Git or a large transfer.
Bind the user's confirmation to an audience version. Check current rights
and that version again at the final admission point. Make the exact receipt
and SQL change atomic. A retry must pass today's access check before it can
return an old receipt. A stale audience must never silently acquire a new
request ID. Show who changed and require a fresh decision.

For reads, check before expensive work and again immediately before
releasing buffered data. Treat already admitted responses as potentially
delivered. An in-flight Git writer must either complete under the old
authority before revocation takes effect or fail without publishing.
Define how team removals, account recovery, expiry and visibility edits
coordinate with that rule. A busy lock must never produce a false
revocation confirmation. Fence surviving Git writers on process death.
If a definitive outcome is unavailable, retain the intent, block additional
writes and report recovery separately from ordinary contention.

Keep durable intents, hashes and receipts for operations crossing SQL and
Git. Restore SQL and all Git stores together offline. Before reopening,
reconcile pending operations and require owner review of restored access.
Protect the space directory and backups with the same OS permissions as
other private project data. Check disk exhaustion, interrupted creation,
abandoned locks and safe reversal of empty migrations. Refuse a downgrade
that would discard grants, audit history, receipts, pending jobs or data.

## Optional release of selected work

The safest initial state has no path from a private PR to public refs.
If approved, add a separate **Prepare public PR** operation. The owner
selects changes against a pinned public base and supplies fresh public
text. Show exact paths, operations, file modes, resulting content, public
author identity and destination before final confirmation. Start with
nothing selected. A diff can miss private data elsewhere in a selected
file. Make the complete exported files reviewable. Reject entries that
cannot be shown faithfully. A human must check the content for secrets.

Build a new commit with only the public base as parent. Keep private
ancestors, author metadata, messages, filenames outside the selection,
comments, votes, attachments and links to the space out of public objects
and events. Public automation and notifications can run once data is
published. Explain that opening the PR is already a disclosure. Require
fresh public checks and approvals. Never use the fork submission route
with the private head. Never stage unapproved objects in public storage,
even temporarily. If the public base, audience, rights or selection change
before acceptance, discard the preview and require fresh review.

A disposable Git 2.56.1 check used a private branch with two commits, a
deleted draft, an extra file and an edited public guide. A fresh commit
containing the selected guide had exactly one public parent. The public
store and a fresh clone both lacked the private commits, the deleted blob
and the extra blob. Both passed strict Git integrity checks. This tested
the object layout only. Server authorization, UI, transport, atomic
publication, concurrent changes and recovery still need implementation
tests. Repeat the [Git experiment](../tests/private_history.py) with
`backend/.venv/bin/python -B tests/private_history.py` from the project root.

## Acceptance gates

1. Compare anonymous, unrelated, uninvited reader, uninvited writer,
   manager, owner, invited reviewer, expired and scoped identities on the
   web, CLI, database projections, Git and downloads. Include two spaces
   with overlapping members and identical filenames and branch names.
2. Exercise a file-only invitation and a full private PR with a comment,
   concurrent updates and a merge. Verify from independent clones that
   public refs and public object contents remain unchanged. Check public
   forks, old clients, search, recent order, counts and event queues.
3. Add, revoke and re-add members during reads and writes. Test simultaneous
   direct and team seats, account recovery, stale browser tabs, an idle
   CLI, public → private → public and a renamed project. Prove what is
   still accessible after each action.
4. Interrupt provisioning, a push, a merge and any public export before
   and after each durable boundary. Replay the same request through a
   restart. Compare disk, database, permissions and independently fetched
   history. Exercise offline restore with withdrawn access and an old host.
5. If release is enabled, verify the publication manifest in a fresh
   public clone including the complete reachable history and event list.
   Check a deleted draft, an unselected file, an unchanged private prefix
   in a selected file, metadata and comments. Show an actionable refusal
   for unsupported content or a moved target.
