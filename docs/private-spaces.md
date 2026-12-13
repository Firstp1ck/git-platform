# Hybrid repositories and private spaces

**Design for council review.** A Hybrid repository has a public project
and one or more independent private audiences. A space contains only
material intended for everyone on its list.
The [client and server contract](space-api.md) specifies the first release.
Where a broader design option appears below, use the contract for this release.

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
  private remote for private history. Set a public write scope independent of all
  private branch and file names. Enable enforcement
  before accepting private writes. Do not auto-create rules.
- **Private → Hybrid.** The current store may contain years of confidential
  history, issues and uploads. Offer the existing, explicit whole-project
  publication confirmation as part of the transition. Alternatively create a fresh Hybrid project and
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

### Compatibility and transitions

Keep the existing `visibility=private|public` contract describing ordinary
readability. Add a mode read and a versioned mode record for every project.
An absent or inconsistent record stops access. Load it with the existing
project lookup. A normal Private or Public push needs no staging, additional
Git command or history traversal. Older clients can use the ordinary view.
Old visibility writes against Hybrid return 409 `mode_transition_required`.
The SQL guard also rejects a direct visibility edit while Hybrid or in
transition. Record a separate monotonic mode version, including changes
that keep the same public audience. Do not repurpose visibility versions.

Keep the project writer lock at the existing stable location in `DATA/repos`
for **all** modes. Always lock projects in ascending numeric order, then
spaces in ascending ID order, then start a short SQL write. Never acquire
a project lock while holding a space lock. Active deliveries and transitions
follow the same order. A transition requires the owner's exact reviewed
project name, destination, version and disposition for every space.
Reauthorize before committing it. Stop new admissions first, settle
accepted writes and already authorized disclosures, hold all remaining
exports, and invalidate queued work against the old mode. Block on any
unresolved receive, proposal import or merge. Keep current public access
through the old view only before the barrier. Return 503 during a move.

A Hybrid repository's public data lives at `DATA/hybrid/OPAQUE.git`, private
data at `DATA/spaces/OPAQUE.git`. Neither uses a symlink or leaves a
writable copy at `DATA/repos/ID.git`. Preserve the ordinary clone URL.
Record the move intent and expected refs, rename on one filesystem without
replacement, sync the directories and verify the destination before
activating it in SQL. Resume exactly that move after interruption. Both
locations populated, neither present or mismatched evidence require
operator recovery. On exit only the public store moves back. Sealed
spaces stay inaccessible with grants, credentials and rules suspended.

Use a fresh random store ID recorded on the mode row and independent
of the numeric repository ID. Prepare and sync the final store under
this private reservation before inserting the ready project, estimate
and mode in one SQL transaction. Clean up an orphan only after proving
no live reservation or mode references it. Never leave a pending non-fork project that an
older create request can complete. Unsupported binaries cannot rely on a
new version marker. Deploy the upgraded database under a new installation
format and restrict its service account and storage to the upgraded host.
Before first enabling Hybrid, stop services, checkpoint SQLite and move
the database to a versioned subdirectory. Reserve the old database
filename as a directory so older executables cannot open or create it.
Block restart on incomplete moves. Keep the existing layout available
to installations that have never opted in. Verify
this barrier by launching the previous binary against a disposable
installation. Only an offline pre-upgrade backup supports rollback.
Protect administrative credentials and backups separately.

Private → Hybrid requires typing the canonical owner/name and confirming
that **the ordinary Git history, issues, reviews, releases and packages
will become public**, subject to existing member-only restrictions.
Make creating a fresh Hybrid project the prominent safe alternative.
Carry out the change as one transition without an intermediate Public
state. Require writers to acknowledge the new public destination before
their first write there. An old private credential must not silently
publish an outstanding push.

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
   The same filename in an unrelated space has no effect here. A person
   who should read only the PDF needs a separate space for that file.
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
  entries. Apply the published direct-write scope to the public remote
  and each private release rule only to its own source. The sole private
  read boundary is the space. No global private path registry or lookup
  of another audience by branch or filename participates in a decision.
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
gp space create 7 --name Release --base main
gp space confirm 7 --plan PLAN --sha256 DIGEST
gp space invite preview 7 SPACE --team release --role reviewer
gp space invite confirm 7 SPACE --plan PLAN --sha256 DIGEST
gp space invite preview 7 SPACE --user ben --role contributor
gp space invite confirm 7 SPACE --plan PLAN --sha256 DIGEST
gp space access 7 SPACE
# Ben creates a space Git token in the browser. gp reads it from
# GIT_PLATFORM_SPACE_TOKEN. Plain Git uses its own path-aware helper.
gp space clone 7 SPACE ./release
cd release
git switch -c candidate
git push -u origin candidate
# An owner previews and confirms the rule before Ben's first shared edit.
gp space rule preview 7 SPACE --branch candidate --base main --path README.md --pusher ben
gp space rule confirm 7 SPACE --plan PLAN --sha256 DIGEST
# Ben checks the audience and rules and renews consent for token 7.
gp space consent 7 SPACE --token-id 7
gp space confirm 7 --plan PLAN --sha256 DIGEST
# Ben commits changes locally. This preview is optional.
gp space preview 7 SPACE --branch candidate
git push
gp space status 7 SPACE --branch candidate
gp space pr create 7 SPACE --base main --head candidate --title "Update guide" \
    --version N --base-oid BASE_OID --head-oid HEAD_OID
gp space upload 7 SPACE ./build.zip --version N
gp space rule pause 7 SPACE RULE
gp space confirm 7 --plan PLAN --sha256 DIGEST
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

A new invitation expands access to every retained tree, even trees with
files since deleted, uploads and conversations. Require explicit review
of the complete audience and historical reach. A narrower selection
requires a separate space. Team grants import current seats and
follow removals only. Identify each seat by its membership lifetime.
Check every path to membership when roles, memberships or owners change.
Only owners and delegated current co-maintainers create spaces. Managers
can invite lower roles to assigned spaces. Owners and managers alone
merge private PRs, and only into private targets without a publishing rule.

Offer **Spaces** to eligible members, owners and delegated creators. In a
space expose **Files**, **Code**, **Pull requests** and **Who has access**.
For a single upload, create an empty audience inline. To share a stored
upload separately, a manager of the source with destination management
rights must approve a new independent copy. Bind both audience versions,
target, filename, digest and original file ID. Charge both copies and audit each side without exposing the other space.
If the caller lacks permission to create a space, offer an existing eligible
destination or ask an owner. A branch or private PR never follows that copy.

Use authenticated sessions with CSRF protection or unrestricted account
credentials for management. Revalidate the account in the management
transaction, without requesting a password through the CLI. Issuing
a Git secret requires a browser session and current password. Require a dedicated space credential for private
Git. Reject repository tokens and unrestricted tokens on that remote.
Reject space credentials on the ordinary remote, including discovery.
Bind the credential to an active user, one space, grant lifetime, read
or write cap, and acknowledged policy version. Permanently revoke on
account recovery, downgrade or loss of membership. Reader expansion or
rule changes suspend writes until the holder reviews and acknowledges
the exact audience, rules and destination for the selected credential
via web or gp. Keep fetch available. Update only its consent version,
without exchanging the secret. No per-push prompt.

Use a stable URL containing the project and space IDs at a distinct
private Git path. Set `credential.useHttpPath=true` locally on a fresh
clone, including the plain Git recipe. A misconfigured helper can cause
a refusal, never a change of destination. No token in a URL or command.
Allow `gp` to infer IDs only from a verified checkout and selected account.
For a missing or mismatched binding require explicit selection. Keep
machine-readable status, one exact retry identity per write and clear
advice on checking the outcome after losing Git's reply.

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
Require dedicated space records and storage outside the ordinary repository
root. A normal repository with a hidden flag risks accidental inclusion in
old queries, command-line tooling and older server versions. Use private PR tables and share pure review logic with
explicit storage and authorization inputs. Never duplicate the merge engine just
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
Team removals, account recovery and expiry invalidate authority in
SQL. Recheck it at the serialized receive decision and again at the
independent disclosure decision. Finish an already accepted private
write only for its recorded audience. Block new invites until settled. A busy lock must never produce a false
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
publication effect. Treat disclosure as final at the authorization step,
before any bytes enter public storage or anyone merges the public PR.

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
  eligibility on every delivery. While active, the source branch admits
  only named current writers, including an owner only when named. Their
  push accepts responsibility for all selected bytes. Git authorship
  does not prove who wrote them. Keep all other private work on different
  branches. Hold publication on merges, imports or non-linear updates.
- Require byte-for-byte equality of every selected file and mode between
  the public base and private baseline. A differing baseline blocks
  activation, even if only punctuation will be edited later. Show the
  differing paths privately and link to their contents. Start a clean branch from the public
  revision to publish a reviewed edit. No automatic backlog or silent
  reset. For an unborn source, first push a branch at the public base,
  then activate the rule before making selected edits.
- Start with one branch update per push, no force, branch deletion or tags.
  Restrict automatic delivery to regular text files with unchanged modes
  under exact paths or segment-bounded prefixes. Allow additions explicitly.
  Check every incoming commit against the recorded source tip, including
  intermediate trees. Read only final bytes for publication. A selected
  removal needs explicit deletion permission. Evaluate moves on the net
  old-to-new diff only. A file added and deleted within the push does
  not count as a removal. Hold when a net deletion on one side coincides
  with a net addition or edit on the other. This conservatively includes
  ambiguous renames, even if the two changes were independent. A copy leaving its source
  intact is an ordinary edit and may publish the complete file. Explain
  that limitation during confirmation. Hold unexpected types or mode changes.
- Use a server-managed public review branch with an independent random
  name. Generate commits with only public parents and predefined public
  metadata. Normal public merge requirements and integrations apply.
  Update the same PR while open. Preserve unrelated public edits by
  leaving them on the target branch. Check the expected public review
  tip and all selected target paths against their approved baseline.
  On conflict, closed or merged PR, missing tip, lost authority or withheld
  change, pause. To resume, preview a fresh matching baseline and confirm
  a new rule and destination. Never silently overwrite a target edit.
- A private-only push advances the comparison baseline without touching
  public objects, refs, events or timestamps. A repeated projection of
  identical bytes is a no-op. A previously withheld change cannot be
  included in a subsequent update unless separately reviewed.

### Protecting the public URL

Reserve the public branch patterns and writable file paths explicitly at
Hybrid setup. The default allows no direct public pushes until the owner
confirms the public scope. Facts about these restrictions are available to
public writers. Never derive them from secret branch or file names. A
private space can have the same branch name as an unrelated public one.
Check every introduced commit against the public scope. Reject known
private-only commits even on another ref. Public seed objects and already
published files remain public. The gateway cannot prevent a person with
both rights from manually copying confidential text onto an allowed path.
A refusal must not identify another space or which member can read it.

Reject unsupported imports, incoming fork proposals and server-side
writes in Hybrid until they use isolated validation and the same policy.
Preserve ordinary Public and Private functionality. Support normal merge
checks on managed public PRs by preparing objects outside served storage
and rechecking the approved tree at admission. Prevent direct writes to
managed refs, including pushes through aliases and old clients.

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

Each authenticated receive stages a single command in a fresh, unserved
store. Stage and validate private input under only its space lock.
A transition first stops new admissions in SQL and then drains projects
and spaces in canonical order. Recheck mode before the durable receive
decision. Never acquire a project lock from inside the private receive.
Release the space lock before preparing any public delivery. Prepare
exports outside both locks using pinned immutable inputs. Take project
then space locks for the final recheck, authorization and installation.
Public direct writes use the project lock. Validate its exact old and new tips,
ref name and reachable closure. Admit only a newly built pack. Buffer
the Git response. No successful reply until the original private ref is
verified and any publication work is durable. The normal discovery
timestamp record cannot substitute for a receive journal.

| Durable point | What recovery may do |
| --- | --- |
| Verified staging only | Discard the stage. No acceptance, publication or public evidence. |
| Receive authorized | Replay the recorded verified pack, old and new ref, actor, credential ID, policy and mode versions and monotonic sequence. Reject conflicting refs. |
| Private ref verified | Record acceptance and unique work for this receive and rule revision together. Return the buffered Git result. A lost reply never creates another job. |
| Export prepared | Keep immutable tree, commit bytes and public pack outside served storage. Before disclosure check both tips, grants and every version again. Pause if revoked. |
| Disclosure authorized | This SQL decision is irreversible. Install only the recorded public objects and exact ref under the same lock. Report that the bytes may already be public even if the PR is missing. |
| Public ref verified | Complete the matching public PR and public events once. Record the private outcome and release the writer barrier. |

An unresolved receive blocks another receive in the same store until
its ref is verified. An irreversible public authorization blocks further
exports on that rule and conflicting public writes until reconciled.
A pre-disclosure hold pauses the rule and immediately releases its
barrier. No private review or subsequent private push waits for a held
export. A later unprocessed update cannot silently replace a queued one.

Use SQL uniqueness for receive sequence, delivery identity, public PR
association and event keys. Never reconstruct the commit from the current
clock. Reconcile an earlier receive before the next one, including a
return to an earlier tree. Report private acceptance and public delivery
separately in web and CLI. Never report “still private” after disclosure
authorization. Seal unresolved conflicts for operator recovery. Reconcile
the journal and stores offline after restore with credentials invalid,
memberships suspended and automatic delivery disarmed.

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

The [Smart HTTP experiment](../tests/private_http.py) also ran against
Waitress with the platform Git adapter and a test-only staging wrapper.
A disposable private project stood in for a space. The public clone
predated it. A refused staged receive left both stores unchanged. Plain
`git push` retained the private tip, excluded an unrelated staged object
and projected only the guide. Installing the identical public pack twice
created one commit. The original clone could fetch that change but could
not fetch private tips or blobs by ID. The server observed both anonymous
and authenticated owner requests. The test uses two separate repositories
and one fixed rule. It does not implement mode transitions, real space
permissions, a journal, crash recovery or PR creation.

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
