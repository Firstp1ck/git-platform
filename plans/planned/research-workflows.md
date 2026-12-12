# Research workflows

Start at 337c733 on the local hosting branch. The [gap inventory](../../docs/research-gaps.md)
maps baseline behavior to the research. Collect the independently proposed
architecture and frontend flows, reconcile the shared contract and have
Astra, Neon and Opus assess it before implementation.

Astra workers own backend, CLI and frontend in separate checkouts.
Integrate in that order on feat/research-workflows. The parent owns docs,
scripts and cross-client checks. Verify upgrade from the first release,
fresh setup, browser and CLI behavior against real Git and SQLite, loss of
access, and recovery after a lost response. Two Sol reviewers check the
integrated implementation, then verify accepted fixes.

## Problems

None recorded yet.

## First implementation

The two Astra proposals agree on a private workflow. See the [shared contract](../../docs/collaboration.md)
and [examples](../../docs/fixtures/collaboration.json). Keep credentials,
visibility and deployment as they are. The other gaps stay visible in the
inventory. A merge endpoint would introduce a second Git writer and requires
an explicit policy for checks, approvals and recovery after ref updates.

1. A reader finds a literal on a branch, opens that line, refines the query
   and files an issue. A writer adds a parent, blocking link and PR. Check
   reciprocal links across clients and reject cycles and cross-repo targets.
2. Start a thread on old line 2 and another on new line 2. Expect distinct
   excerpts from the fixture. Move the branch. Check a stale new submission
   fails, a retry works and the historical thread still accepts replies.
3. Mark a notification done in one client and restore it in the other.
   Check the other recipient, a replay following a new action and revocation.
4. Keep existing general comments, token handling and tests working.
   Use the existing stack and locked dependencies. No public services.
