# Discussions and pull requests from forks

Today a signed-in visitor can make an independent copy of a public repository
but cannot ask a question outside an issue or send a fix back. A maintainer
should be able to invite both contributions without granting push access.

## Decisions and sequence

Work on `feat/research-workflows`. The feature comparison at `03f0379`
records both missing workflows on the personal discovery release. Keep this
design separate from the concurrent performance pass until integration.

1. Two read-only Astra planners traced the Git, permission, UI and CLI paths.
   Both proposed explicit publication of a contributor's chosen revision.
   A fork starts private. Later pushes must never update a public PR by
   surprise. A colon in the displayed head prevents an old client from
   checking out the upstream branch with the same name.
2. Freeze [the contract](../../docs/community.md), shared JSON examples
   and acceptance scenarios. Ask Astra, Opus and Neon for independent
   agreement on authority, recovery and user workflows. Resolve objections
   and repeat the design review on a frozen commit before dispatch.
3. Give three Astra workers the same integrated base in isolated checkouts.
   Backend owns backend/ including migrations, SQL guards, Git protocols,
   authorization, recovery and real Git tests. CLI owns cli/ including
   command help, validator tests, actual checkout tests and the user guide.
   Web owns frontend/ including phone, keyboard and browser tests. Each
   commits its changes and reports the base, head, verification and limits.
4. Parent owns root tests, scripts, contract, fixtures, documentation and
   integration. Exercise new clients on the previous host, integrate all
   layers, then test previous clients on the new host. Review with fresh
   Sol readers, repair verified defects and recheck their affected paths.
   Update the GitHub comparison only after those workflows work together.
   Archive this plan after combined verification. No remote publication.

## Acceptance

- A signed-in visitor opens a public question, receives a reply, marks an
  answer and follows the link. Exercise answer replacement, moderation,
  lock, stale edits, replay, ordering, anonymous reads and loss of access.
  A private member can participate. A visitor cannot read private threads.
- A private direct fork proposes main into public main. Verify source-only
  history is limited to the confirmed ancestry. Inspect smart HTTP discovery,
  fetch, rejection of direct ref writes, fresh checkout, isolation from
  branches, author replies and update. Verify votes and queued work are
  stale after update, even A → B → A. Merge and squash through normal rules.
  No automatic or manual workflow may run an external pull head.
- Exercise audience changes, scoped credentials, aliases, source loss,
  wrong authors, ID reuse, missing tips, limits, stopped writers, interrupted
  imports, unexpected refs and acknowledgement loss. Inspect Git and SQL
  independently after recovery. Restore a populated installation and verify
  data, immutable refs, receipts and guarded downgrade.
- Use disposable local accounts, Git and Waitress, both CLI modes, and
  headless Chromium with desktop and 320/375 px examples, keyboard focus,
  reduced motion and zoom. Check drafts, login returns, empty/error states,
  copied links and consent resets. Run repository checks, migration drift,
  restore and impacted earlier release suites, recording exact evidence.

## Feasibility

A local Git 2.56.1 probe advertised and fetched a proposal tip with
`transfer.hideRefs=refs/git-platform` and
`uploadpack.hideRefs=!refs/git-platform/proposals`. The merge evidence stayed
hidden and receive-pack rejected deletion. Repeat over real smart HTTP.

## Problems

Opus was unavailable on both Antigravity and Claude because of quota limits.
Use the standing Sol fallback and record two inference providers.

The original CLI resolves pull heads only on the target. Preserve its safe
refusal on fork labels, and verify the exact advertised revision in new clients.

## Design review

Round one at `894a40f` returned 8/10 from Astra, 8/10 from Sol in the Opus
slot and 7.5/10 from Neon. Reopening keeps the submitted ref, which can
have a lower suffix than the current generation. The checkout test reopens
before fetching and updating. The participant descriptor permits scoped
timeline reads and collaboration within the existing grants. Pending and
anonymous examples now pin update flags, receipt order and error precedence.

Use the integrated performance fixes at `c51e189` as the implementation
baseline with the final contract. Branch only after the design recheck.
Use read_snapshot for SQL-only reads, preserve deferred lifecycle loading
before reconciliation, and keep exact fallbacks for batched Git ref reads.
The CLI now builds only the selected parser group. Test new subcommands with
global flags. The old release at `241bdd6` supplies the 0012 restore fixture.
Check each older migration refusal at its own immediate successor so a
successful reversal of an empty newer schema cannot mask the assertion.

Round two reviewed the revised contract at `886cc36`. Astra, Sol and Neon
each agreed at 9/10. Confidence was 97, 92 and 92 out of 100 respectively.
This was a degraded council with two inference providers. After review we
passed the environment to the browser harness, isolated the pin downgrade
check and preserved historical merge evidence for unreadable target refs.
Use the integrated tip containing those fixes for all three workers.

## Implementation and verification record

All three Astra workers started at `aa3867a` in separate checkouts.
The parent owns the user and operator guides, the comparison, upgrade
scenarios and live tests. The pre-integration suites passed for 313
backend and 187 CLI cases, all eight existing live browser modes, the
sandbox, HTTPS, interrupted pushes, large forks and concurrent uploads.
The community fixture and browser syntax checks passed.

The CLI, web and backend changes are integrated. The two independent
implementation reviews and their rechecks led to fixes through `8410442`.
Publication now binds the reviewed upstream name, verifies the exact
proposal ref and requires the first revision in SQL. The web client
withdraws inaccessible source details and preserves recoverable drafts.

The full check passed with runner execution enabled, 340 backend tests,
203 CLI tests, 40 web unit tests, 212 Chromium cases, upgrade and all nine
live modes. Focused backend and browser checks covered the final fixes.
The restore suite passed with browser checks. Live Git and both clients
verified moderation, answer selection, private fork publication, explicit
updates, checkout after reopening, stale queue entries, required checks
blocking untrusted jobs and merge after source loss. The comparison now
records both features and their limits.
