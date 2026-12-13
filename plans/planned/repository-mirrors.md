# Repository mirrors

When a maintainer wants a second Git server to follow a project, the current
host offers a manual transfer. The owner should be able to choose the source,
review the destination and history involved, start a sync, and see why an
update stopped. A mirror must preserve unrelated work and the separation
between Hybrid public history and private spaces.

Work starts on `feat/repository-mirrors` from `3635c5a`. No real remote
will be changed during development. Test with disposable Git servers and
synthetic accounts. Use the existing platform conventions for permissions,
write receipts, operator commands and older clients.

## What other hosts do

[Forgejo's mirror guide](https://forgejo.org/docs/latest/user/repo-mirror/)
covers native incoming and outgoing replication. A pull mirror starts during
migration into a new repository. Push mirrors attach to an existing project,
can filter branches and can sync after a push. Both directions support a
timer and **Synchronize Now**. The guide warns that outgoing updates can
overwrite work. It also describes HTTPS tokens and SSH deploy keys for pushes.

[GitHub's duplication guide](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository)
describes a separate mirror clone, periodic fetch with pruning and a mirror
push. It handles LFS objects in a separate step. [GitHub Importer](https://docs.github.com/en/migrations/importing-source-code/using-github-importer/about-github-importer)
can bring over source and commit history once. Issues and pull requests stay
on the original host.

Use Forgejo's settings and sync controls as the starting point. Show which
server owns each direction. Git Platform advertises some fork proposal refs
and stores merge evidence. A blanket mirror of every ref would copy more
than a maintainer selected. Limit transfer to selected branch and tag history.
Keep private spaces, platform records and Git LFS payloads outside this scope.

## Confirmed choices

Support both directions with a single direction per mirror. Keep existing
destinations on Preserve. An owner who wants Exact creates a separate empty
destination first. Never convert an existing populated repository to Exact.
The original and any earlier copy stay untouched. Support operator-approved
remotes and owner-entered HTTPS URLs with optional credentials.

## Delivery and proof

1. Review the contract with the design council against the existing Git
   transport, repository modes, authorization, discovery and recovery.
   Resolve material issues before starting isolated implementations.
2. Freeze the same wire examples and behavior for the backend, CLI and web
   workers. Each owns only its directory. The integration owner maintains
   this plan, shared fixtures, cross-client tests, docs and the comparison.
3. Inspect worker changes and integrate clients then backend on this branch.
   Verify owner setup, manual and scheduled operation, conflicts and recovery
   across the live clients. Compare exact branch and tag IDs on both sides and
   verify independent work and private objects stay out. Test older clients,
   upgrade and restore with disposable data.
4. Get independent implementation review, verify accepted fixes, record the
   checks and remaining limits, then archive this plan after verification.

## Problems

The first Opus design review hit the Claude weekly limit. The same slot
also hit the Antigravity quota. Sol filled it under the configured fallback.
This reduced the council to two inference providers.

Context7 reached its monthly quota. Checked the transfer rules against
the [Git pack protocol](https://git-scm.com/docs/gitprotocol-pack) and
ran the actual Git commands against a disposable HTTPS peer.

The first live run returned 404 to anonymous users. The mirrors endpoint
now uses the ordinary owner check, which returns 401 in that case. The
first worker version also rebuilt and sent all selected history on every
sync. Reused verified tips and measured the transferred bytes in both
directions. The local staging and verification limit still applies.

## First council and initial checks

Astra (7/10) demonstrated that an administrator can change the remote
default without moving branch IDs and that a filtered listing looks like
a deletion. Accepted both findings. The [updated design](../../docs/mirrors.md)
requires a dedicated new Exact target, an authoritative source view and
remote enforcement for changes of default. Sol (8/10) agreed to proceed
to a detailed contract. Accepted the baseline clarification. The deletion
example starts after verified replication. The contract also defines
recovery, mode transitions and disarm.

The [Git experiment](../../tests/mirror_git.py) passed on Git 2.56.1.
A stale deletion blocked both the advance and annotated tag. An approved
batch left the independent branch alone and excluded the unselected commit
and blob. This tests local Git primitives only. The live owner-control
check in [mirrors.py](../../tests/mirrors.py) fails on the old server at
GET /repos/1/mirrors with 404 as expected. Its fixture check passes.

Neon (5.5/10) held implementation. Accepted the drift table, source
deletion after a successful baseline, HEAD discovery, same path across
different hosts, pinned network boundary, rotation without losing the
baseline, credential and wire details, mode and local-writer fencing,
recovery, limits and compatibility checks. Rejected a blanket claim that
GitHub lacks atomic pushes. [GitHub's own stack tool](https://github.com/github/gh-stack)
describes atomic pushes. Check actual capabilities per connection.
Require atomic support for multiple ref changes, and allow individual
updates with an expected ID. Do not fall back to sequential writes.
A busy link rejects removal until recovery has made its outcome visible.

## Second council and test boundaries

At `362ce96`, Sol (8.5/10) agreed. Astra (8/10) confirmed the Exact
safeguards and asked for a rule excluding the private Git route in
owner-supplied URLs. Accepted. The contract and two direction checks at
`683c73f` cover that route. The disposable peer answered authenticated
Smart HTTP discovery over verified TLS. This verifies the test setup.
The old CLI failed the expected older-host guidance check because it
does not recognize mirror commands.

The integration owner runs these checks on the combined branch.

- `tests/mirror_git.py` exercises the Git primitives independently.
- `tests/mirrors.py --examples` checks the shared control examples.
- `tests/mirrors.py --tls --browser` exercises the real worker and peer,
  filtered branches and tag identity, empty Exact target enforcement,
  transfer in both directions, CLI setup and phone pause with a reload.
- `tests/mirrors.py --previous PATH --browser` checks a populated upgrade
  with the backend and CLI from `3635c5a` and the current web build.
  PATH points to the extracted backend with the old CLI alongside it.
  Add the passing scenarios to the ordinary and restore check scripts.

Backend owns all of backend/, including migration 0015, worker, API,
catalog, Git and credential handling, transaction and recovery tests.
CLI owns cli/ including its guide, validation and loopback tests. Web
owns frontend/ including Settings, accessibility, screenshots and browser
fixtures. Each implementation uses a separate clean worktree based on
the reviewed contract. Parent owns root tests, integration and review.

Neon (7/10) held dispatch. Accepted all five findings. A Public → Hybrid
→ Public round trip keeps the visibility counter, so ordinary links also
check the saved mode version. CLI creation and reconnect use explicit
reviewed flags. Acceptance retries an original request after operator
rotation and removal. The ref table now protects independent names first
selected after a successful sync. A DNS lookup may return several global
addresses. The worker checks the whole answer and pins one address.
Discovery refresh must respect unresolved pull attempts even with
`--accept-gap`. Require backend regressions for both mode transitions,
independent name collisions, mixed DNS answers and discovery fencing.

## Third council and implementation

All three reviewers agreed at `88854fa`. The council reviewed the design
only. The three Astra workers started at `deb853c` in isolated worktrees.
The parent added acceptance cases for a destination-only branch created
after a verified sync, a Preserve batch blocked by deletion, a prefixed
private-space URL during reconnect, both mode transitions, replay after
another operator rotation and repeated disarm after an offline restore.
The existing host accepted the empty-project mode changes in isolation.

Deferred Neon's optional request to repeat the mode-version rule in
three earlier summaries in the contract.

1. An owner can return to Public after using Hybrid.
2. The identified wording difference has no demonstrated effect on the owner.
3. There is no state change from the wording itself.
4. The detailed contract explicitly requires checks at all six sites.
5. Repetition would touch three passages in one document with no production code.
6. Every implementation of this contract needs the same rule.
7. The live scenario checks actual link availability on both transitions.
8. Duplicating the requirement risks drift between the summaries.
9. The single storage rule and explicit regression are sufficient.

## Client integration

Integrated the CLI commit `395447e` at `ec068cd`. All four changed paths
were under cli/. The worker reported 227 passing CLI tests and a final
11-test mirror rerun. On the integration branch, a disposable host with
the unchanged `3635c5a` backend returned 404. The new CLI explained missing
mirror support and returned the ordinary repository details unchanged.
The CLI worktree and its merged local branch were removed.

The previous host also confirmed the access expectations for owner
settings. Anonymous requests return 401, signed-in outsiders get 404 on
a private repository, and a writer gets 403 on both reads and writes.
The live mirror check now covers all three cases and verifies that an
hourly link does not contact its peer before the interval elapses.

Integrated the web client `5ec1090` at `f98322d`. All nine paths were
under frontend/. The worker reported 49 unit and 244 Chromium tests
passing. The integration build passed with the existing Vite warnings.
Headless Chromium opened Mirrors on the previous host and returned to
Integrations without losing access. Removed the merged local branch and
disposable web worktree. The full TLS scenario now uses the web client
to approve an Exact push requested in the CLI. It checks the reviewed
digest, both confirmations and the absence of a transfer until the next
worker run.

## Backend integration and final verification

Integrated backend commit `b95a960` at `69c5527`. Its 23 paths were under
backend/. The worker reported 369 passing Django tests and 25 optional
operator sandbox skips. Removed the merged backend branch and worktree.
Sol reviewed the clients and backend independently and reported no
material issues. The parent corrected the owner check at `1ce75ce`
and added incremental transfers at `c8f678a`. A fresh Sol review of
these two fixes found no remaining issues.

The combined branch passed the following checks.

- The Git experiment, Django system and migration checks, Ruff and all
  32 catalog and mirror tests passed. With a 256 KiB random file in the
  shared history, the next small update transferred less than a tenth
  of that size in each direction. The pull request to the peer omitted
  the independent local branch tip.
- Headless Chromium, the CLI and the worker used a disposable TLS peer.
  The test checked both directions, annotated tags, Preserve conflicts,
  Exact refusal on a populated target, preview approval, pause, scheduling,
  mode changes, operator changes and replay. No production peer was used.
- The previous-release client and server tests and the complete browser
  restore script passed. Running disarm twice kept restored links paused.
  Added the new scenarios to the ordinary and restore scripts.
- Integration, landing, community, automation, Hybrid and interrupted
  receive regressions passed. Reused the worker suite results for unchanged
  code and reran the focused tests and live transfers after the last fix.
  The full check script was not rerun as a single command.

The guide covers the operator timer and the HTTPS and pack limits.
The GitHub comparison now includes mirroring. Verified the 55 task
ratings against the summary and checked local documentation links.
