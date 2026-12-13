# Hybrid repositories and private spaces

**Design for council review.** A Hybrid repository has a public project
and one or more independent private audiences. A space contains only
material intended for everyone on its list.
The [implementation plan](../plans/planned/private-spaces.md) records the
user workflows and the questions for the council.

## Choosing a repository mode

Show the same three choices in **New repository**, **Settings → Access**
and `gp repo create --mode private|hybrid|public`. Keep Private selected
by default. Only the project owner can change mode. Keep existing public
and private repositories in their current modes on upgrade.

| Mode | What people can see | What happens on push |
| --- | --- | --- |
| Private | The owner and existing project members can read the repository. | Existing Git transport and permissions. |
| Hybrid | Anyone can read the public project. Each private space has its own audience. | The gateway checks **every** destination, including the public URL. A space push can also publish matches under a confirmed rule. |
| Public | Anyone can read the repository. | Existing Git transport and permissions. |

**Hybrid is a publication decision.** An empty Hybrid project starts
with an empty public history and no automatic sharing rules. A private
branch starts from a chosen public base or an empty private store. To
publish the first file from an empty base the owner must first establish
a public branch, for example by pushing a public README. Disable actions
that require a public parent until there is one.

### Changing an existing project

- **Public → Hybrid.** Show what is already public. Preserve existing
  public refs, grants and links. A newly protected path cannot retroactively
  hide those copies. Existing clones keep fetching public changes from
  the same URL. Even a newly invited user must select an authorized
  private remote for private history. Reject conflicting public paths or branch names and
  help the owner choose a new private destination. Enable enforcement
  before accepting private writes. Do not auto-create rules.
- **Private → Hybrid.** The current store may contain years of confidential
  history, issues and uploads. Offer the existing, explicit whole-project
  publication confirmation with a clear list of consequences, followed
  by gateway activation. Alternatively create a fresh Hybrid project and
  keep the existing Private project untouched. Never automatically copy
  the old contents into either the public view or a new audience.
- **Hybrid → Public or Private.** Stop new private writes and pause rules.
  Reconcile in-flight work. Require explicit resolution of every space
  before disabling the gateway. An owner can seal spaces for retention
  with access suspended, keeping their stores separate. Preserve audit,
  receipts and backups. No transition publishes, folds in or deletes
  private work. Returning to Hybrid requires a fresh audience review and
  separate rule confirmation. A change to Private cannot recall public
  clones. Preserve ordinary Private ↔ Public behavior for other projects.

### Compatibility decision for the council

Existing clients and SQLite constraints use `visibility=private|public`.
Keep it describing the audience of the ordinary repository. Represent
Hybrid separately with a versioned, server-owned mode record. Expose
the mode on a new read and use a separate owner-only command to preview
and confirm transitions. Make a new Hybrid repository atomically or leave
it inaccessible. Never implement creation with successive public API
calls that leave a normal write window.

Recheck the mode version for each admission under the same writer lock
as the transition. Fence queued operations, active transfers, aliases,
legacy visibility edits and old server binaries. A missing, unreadable
or inconsistent mode record during recovery must not select ordinary
transport for a Hybrid project. Evaluate a separate on-disk location
for its public store and a version marker in the installation. Refuse
unsupported routes until they enforce the same decision. In particular
an older client cannot turn off Hybrid by calling the visibility API.
The compatibility tests must prove that a normal Public or Private push
does no staging, rule evaluation or additional history traversal.

## What the lock means

The project owner and the people listed for a space can read its contents.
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

## Push gateway

The gateway belongs on the server, at the point where the host accepts
Git data. Both ordinary Git and `gp` must go through it. The client helps
the user choose an audience and inspect the result. The server determines
what can be stored, where it can be read and who may publish it.

### One example

Ben works on a private branch with people from the Release team. His push
changes `README.md` and `internal/pricing.pdf`. An earlier commit added
and then deleted a draft. The owner already confirmed a rule that publishes
changes to `README.md` from Ben's branch into a public PR against `main`.

1. The gateway identifies Ben and the selected destination. It checks the
   current grant, branch rules, file policies and any limits. The original
   commits can go only to a store whose readers are allowed to see every
   object in that history. A private push that succeeds updates exactly the
   private ref Ben requested. His local and remote commit IDs agree.
2. The gateway can show Ben the resulting private revision, eligible public
   changes and withheld paths. Only authorized recipients see the report.
   If a second team owns a restricted path that Ben's space cannot read,
   refuse the whole update. Even a temporary copy of the original commit
   in that space would share too much.
3. The gateway automatically applies the approved rule to the final
   README. It rechecks rights, rules and both tips before disclosure,
   writes a new commit with a public parent and opens or updates a PR.
   The old draft, PDF, private commit messages and review notes stay private.
   Record the mapping between both commits only in the private space.
4. The public URL advertises only public data. Nobody following a public
   checkout needs to install a custom Git client. A private checkout uses
   the space's URL and cannot push to the public repository by default.

Git cannot give two readers different trees for the same commit ID.
Changing the tree or parents [creates a new commit](https://git-scm.com/docs/git-commit-tree).
A successful push must never report a different revision as the one sent.
Git's result describes the original destination. Publication has its own
receipt and status. A publication failure leaves the private work intact.

### Admission and enforcement

- Resolve the numeric project, private audience and allowed operation before
  serving discovery or accepting the request. Canonical and renamed URLs
  share one policy. Select the store before advertising refs. Never advertise
  private branch names or negotiate private objects on a public connection.
- Keep policy in the host database. A committed file or a local Git setting
  can suggest a destination, never change access. Start with explicit
  branches, exact file paths and directory prefixes. Compare literal Git path
  bytes on segment boundaries. Reject ambiguous paths or unsupported
  entries. An inherited restriction cannot be relaxed by a child rule.
  A write must satisfy every matching rule. Require a new audience for an
  incompatible combination. A policy edit cannot undo earlier disclosures.
- In Hybrid mode cover every inbound path including
  ordinary receive-pack, aliases, tags, the web editor if added, fork
  submissions and updates, merges, imports and file upload APIs. Forbid
  unsupported operations until they have equivalent checks. A private-only
  branch or restricted path sent directly to the public URL must fail before
  publication. Return a generic refusal to people outside the audience.
- Keep incoming objects in an isolated, non-served staging area. Validate
  the complete proposed ref set and newly introduced ancestry, including
  merge parents, earlier trees, removals, renames, object types and tags.
  Never accept a final diff as proof of a safe history. Enforce deadlines,
  pack and traversal limits before committing. Reject an unsupported batch
  as a unit. Rebuild the admitted reachable closure for the destination.
  No unrelated input objects may follow it. Do not copy a raw incoming pack
  into a public store, even for a push whose public tip looks safe.
- [Git's pre-receive hook](https://git-scm.com/docs/git-receive-pack)
  can reject a staged push in quarantine. Passing it admits the pack, so a
  hook alone cannot split a mixed history or remove unrelated objects.
  Require staged receive and independent publication for mixed pushes.
  Preserve hook protections for missing branches and
  reserved refs. Never execute code supplied by the project.
- Pin the actor, credential scope, destination, previous and proposed tips,
  policy and audience versions. Recheck them under the writer lock before
  accepting. A failed check leaves destination refs and object stores
  unchanged. Reconcile a crash after durable acceptance from that exact
  decision. Report an uncertain acknowledgment honestly. Give the client a
  way to look up the attempt without revealing other users' submissions.
- Path rules limit what the gateway can publish. They cannot identify
  content someone manually copies into a different file. A release preview
  must show the actual exported bytes and public metadata. Never promise
  to recall previously distributed data or detect every secret.

### Proposed CLI

Use the existing account selection, verified host, Git process isolation,
JSON output and retry conventions in `gp`. The following examples are
proposed commands for discussion. IDs and digests stand for values printed
by the previous operation.

```sh
gp space create 7 --name Release --team release --role reviewer
gp space invite 7 SPACE --user ben --role contributor
gp space access 7 SPACE
gp space clone 7 SPACE ./release
cd release
git switch -c candidate
git push -u origin candidate
# An owner previews and confirms the rule before Ben's first shared edit.
gp space rule preview 7 SPACE --branch candidate --base main --path README.md --pusher ben
gp space rule confirm 7 SPACE --plan PLAN --sha256 DIGEST
# Ben commits changes locally. This preview is optional.
gp space preview 7 SPACE --branch candidate
git push
gp space status 7 SPACE --branch candidate
gp space pr create 7 SPACE --base main --head candidate --title "Update guide"
gp space upload 7 SPACE ./build.zip
gp space rule pause 7 SPACE RULE
```

Show the selected account, project, branch, destination, actual readers,
policy conflicts and intended effect before a sensitive operation. Avoid
copying private names into public links or shell history where an opaque
identifier will do. Give script users a noninteractive confirmation that
covers exactly the reviewed plan. Changes invalidate it. Never put secrets
in arguments. A web confirmation must bind the same plan. The council
should compare the examples with a shorter flow that infers safe defaults
only from a verified checkout. A CLI preview is advisory until the host
has verified the pushed bytes.

## Access proposal

| Role | Rights in one space |
| --- | --- |
| Owner | Always listed. Creates spaces, appoints co-maintainers, manages membership, archives and authorizes public release. |
| Manager | Manages this audience and its work. Can invite reviewers and contributors, but cannot grant management or activate a public rule by default. |
| Contributor | Uploads, edits branches and proposes changes. Can review someone else's work. |
| Reviewer | Reads all space content, downloads, clones, comments and reviews. |
| Viewer | Reads all space content, downloads and clones. |

A co-maintainer is a current project writer explicitly delegated by the
owner. Delegation allows creating new spaces and managing ones they create
or are assigned. It grants no visibility into other spaces. Losing the
writer role or delegation removes derived management access, including
on spaces they created. Preserve only separately authorized lower rights.
An owner can always see and recover their spaces. Only the owner can
delegate the separate right to approve a publication rule to a specific
co-maintainer for a specific space and public target. Revoke that right
when management or public write access ends. Pause their rules at once.

Use a named active account as the basic grant. A team can select a set of
people for review. Show the actual list and check its version on save.
Record the source of each selected seat. Removing someone from the team
removes that seat transactionally. Adding them back, or adding a new team
member, requires a fresh invitation to see existing history. Show all
remaining access paths when removing one. Offer a single **Remove all
access to this space** action that removes all direct and team seats.
Never add a person to a project team as a side effect of an invitation.

When a maintainer removes a project member, show any independent space
grants they can manage. Suspend all grants and publication rules on exit
from Hybrid. Revocations and grants must cover web, CLI, Git,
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

## Automatic publication under pre-approved rules

The maintainer confirms a rule once. Each eligible push then publishes the
matching content automatically. Ordinary Git works without `gp`. A private
review, a push to another branch or an upload outside the rule has no
publication effect. Public visibility begins when the generated commit
becomes fetchable, even if nobody has merged the public PR.

### What a maintainer approves

Show the named public destination, source branch, who may trigger the rule,
allowed paths, allowed operations, public commit identity and message,
and whether public jobs and events can run. Display a worked preview and
a prominent warning that **future matching file contents will be public
without another prompt**. A path rule can publish a confidential sentence
typed into an otherwise public file. The preview illustrates the rule and
cannot predict future bytes.

- Default to no publication. Start with one exact source branch in one
  space, one public target, named authorized pushers and explicit file or
  directory selections. Only the owner or an explicitly delegated publisher
  with current public authority may activate a rule. A private invitation
  or a team change must never confer publishing rights. Resolve overlapping
  restrictions in favor of privacy, reject ambiguous policy at save and
  withhold publication on a runtime conflict.
- Bind the confirmation digest to project and space IDs, both tips, the
  source and destination branches, audience, credential identity of the
  confirmer, policy versions, authorized pushers, file rules, operation
  types, public metadata and destination behavior. Store an immutable
  reviewed rule revision and an audit entry. Never accept configuration
  from a pushed commit. Recheck the owner's delegation and current pusher
  eligibility on every delivery. A newly invited contributor must not
  smuggle their work through a later authorized push. Discuss restricting
  triggering branches to approved writers and requiring explicit review
  after a merge from another source.
- Activation records a baseline and previews pre-existing differences.
  Do not publish a backlog by enabling a rule. For each subsequent update,
  derive additions and edits from the previous accepted private tip to
  the new tip. Read bytes from the final tree, never intermediate commits.
  Permit only regular reviewable files initially. Require separate opt-in
  for deletions. Treat a rename as a removal and an addition. Hold a
  cross-boundary move for review. Git stores snapshots, so rename detection
  is heuristic. Withhold ambiguous changes rather than relying on a score.
  Reject symlinks, submodules, unexpected mode changes, path ambiguity,
  unsupported content and excessive sizes in the proposed export.
- Use a protected, server-managed public review ref and a new public PR as
  the proposed default destination. Subsequent eligible pushes update that
  PR while open. Never write directly to a protected target or transfer
  private votes. Keep the public title, message and author independent of
  private metadata. Generate the next public tree by applying only approved
  changes to the previous public state. Preserve unrelated public edits.
  Refuse drift in the affected public paths, a changed target, rewritten
  source history or an unexpected PR state. Define explicit rebase and
  resume behavior for a closed or merged PR before implementation.
- No change to published content means no public commit, event, counter
  or timestamp. A private-only push still advances the private comparison
  baseline. A missed or withheld update must not slip into a later export.
  Pause that rule until an authorized person reviews a fresh baseline.
  Preserve the private work and explain the hold privately.

### Durable result and recovery

A successful Git acknowledgment refers to the original private ref. A
second durable record tracks automatic publication. Tie the receive intent,
ordered source update and exact rule revision together before acknowledging
a publishable push. Recover interrupted receives by verifying refs and
saved evidence under the writer lock. A rejected push produces no export.
Reconcile a lost acknowledgment with one publication per accepted update,
including when later pushes return to a previous tip.

Process in order under bounded locks. Pin the staged export, public expected
parent and policy versions. Revalidate membership, authority, audience,
rule and repository visibility immediately before irrevocably authorizing
disclosure. If a rule was paused or revoked before that point, hold the
export. After it, finish only the approved bytes idempotently, including
after a crash. Never silently run an old job against the newest branch.
Notify the publisher privately of a hold or recovery requirement. A paused
rule cannot withdraw bytes already sent. Restored automatic rules and
pending work require offline reconciliation before reactivation.

Build a new commit whose parents are exclusively public. Keep private
ancestry, metadata, filenames outside the selection, messages, PR links,
votes, attachments and internal audit IDs out of public objects and events.
No private head may be an input to the public fork publication route.
Opening the PR triggers the normal public rules and can trigger external
integrations. Never put unapproved objects in public storage, even briefly.

### Git experiment

The [Git experiment](../tests/private_history.py) uses two test hooks on
a disposable bare repository. The first refuses pushes until the branch
is enabled. The second automatically copies the regular file `guide` from
each accepted tip into a public review branch. Run it from the project
root with `backend/.venv/bin/python -B tests/private_history.py`.

On Git 2.56.1 a refused push retained no incoming objects. Two mixed
pushes produced two public commits without manual intervention. A
private-only push in between left public objects and refs unchanged.
The public store and a new clone contained exactly the expected objects.
Both excluded the draft deleted earlier, the internal files and every
private commit. A clone created before the private store existed fetched
both public updates. Fetching the private branch or either private tip
by ID from the public remote failed. All stores passed strict Git integrity checks.

This tests local Git with a fixed rule and a known fixture. Production
still needs the gateway, identity checks, isolation of incoming packs,
durable rule decisions, smart HTTP, private PRs and recovery.

## Acceptance gates

0. Create each mode and exercise every mode transition with both clients.
   Test a concurrent push via an alias, an older server, an ordinary
   visibility edit, a queued merge, a lost acknowledgment and a restore
   mid-transition. Keep a pre-Hybrid clone, fetch and pull public changes
   over smart HTTP, and verify the public remote cannot supply any private
   branch, commit or blob by name or known ID. Repeat with an invited
   identity on that same URL. Verify that sealed content stays separate. Compare
   the Git processes and timings for unchanged Public and Private modes.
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
5. Verify the publication manifest in a fresh public clone, including
   the complete reachable history and event list.
   Check a deleted draft, an unselected file, an unchanged private prefix
   in a selected file, metadata and comments. Show an actionable refusal
   for unsupported content or a moved target.
6. Push identical fixtures with plain Git and through the CLI. Confirm
   matching files publish without a second prompt. Inspect the public PR
   after a second push, a private-only push, a rule pause, a stale rule,
   revoked publishing authority, a source rename, a concurrent public
   change, failed delivery and a repeated push after a lost acknowledgment.
