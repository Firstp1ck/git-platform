# Research workflows

Start at 337c733 on the local hosting branch. The [gap inventory](../../docs/research-gaps.md)
maps baseline behavior to the research. Collect the independently proposed
architecture and frontend flows, reconcile the shared contract and have
Astra, Neon and Opus assess it before implementation.

Astra workers own backend, CLI and frontend in separate checkouts.
Integrate independent clients once compatible with the existing server,
then verify the combined changes on feat/research-workflows. The parent owns docs,
scripts and cross-client checks. Verify upgrade from the first release,
fresh setup, browser and CLI behavior against real Git and SQLite, loss of
access, and recovery after a lost response. Two Sol reviewers check the
integrated implementation, then verify accepted fixes.

## Problems

The live pin-order test initially compared every field of a guest's
view with the editor's view. The owner has different permissions.
Compare the ordered IDs and separately require visitor access with no
push rights. The repeat passed.

The keyboard regression test for advanced filters initially matched
both the Exact owner field and its removal link. An exact label now
checks the field after submitting with Enter.

Running the upgrade check without an archived integrations server
started the current server at migration 0010. It could not check
pending receives. At 509f94d only the downgrade assertion needs the
old schema in that mode. The standalone check and all nine archived
upgrades with Chromium passed.

The first nine-release restore run passed the discovery upgrade but
failed the older advice guard check. The test compared the schema
before a valid 0012 reversal with the schema after 0011 refused to
reverse. Start both advice checks at 0011 and reapply 0012 afterward.
The repeat passed, including the original full schema comparisons.

The first scoped-owner test only checked the expected role and absence
of owner rights. A write token also matched the visitor filter. The
added regression returned one row instead of zero before c0ee8b2.
Count the actual owner as a member even when the credential reduces
their effective role. Both scoped roles now pass.

The first Stage 6c compatibility run stopped before the browser checks.
My temporary copy of 5734086 lacked the shared JSON fixtures. I included
them and reran both checks. The current clients completed moderation,
delivery history and a verified merge against that older service.

The first integration rollback check tried to remove the admission
audience of a run created on the new server. Migration 0010 correctly
refused. Dispatch on the archived workflow server instead, back up its
data and replay on the upgraded copy. All six restore baselines passed.

The first local push experiment reached its six-second subprocess
deadline during high disk pressure. Cleanup overlapped a Git writer.
Confirmed the writer had stopped before removing the disposable data.
Use a process group for Git and wait for the entire group before cleanup.
The narrower isolation test passed with fsync off only in a disposable
receiver. A fresh receiver with ordinary durability settings also passed.
Both follow-up checks completed in under a second. No production setting
changed. Context7 still reported an exhausted monthly quota, so I used
the installed Git and its official reference.

The stage 6a combined check exited with signal 15 after 151 seconds
during CLI tests. The resource controller recorded zero OOM kills.
The shell did not report why it received the signal. Preserve the
completed checks and run the CLI and remaining live checks separately.

Antigravity reported a five-hour third-party usage limit before Opus
returned any automation round-one findings. The configured fallback
was GPT Sol through Codex. This reduced the panel to two inference
providers. Sol agreed with Astra's four objections and found no others.

Distribution acceptance on disposable archives of the backend (123f652),
web (ac2f99e) and integrated CLI hit intermittent stalls on the shared
Btrfs volume. A visibility change, offline withdrawal, fresh migration
and sign-in each timed out on separate runs. The kernel reported waits
for filesystem transactions and log commits, including on unrelated
writes. The initial restore copied the large upload fixture twice.
Move bulk transfers after restore, reuse the installed frontend
dependencies when the lockfile matches, and measure bulk requests and
peak server RSS separately. Keep the original service timeouts.

On one run the four 16 MiB uploads finished with a concurrent comment
in 1.491 seconds. The comment took 0.071 seconds and peak server RSS
was 232.9 MiB across that installation. The later restored withdrawal
timed out. Treat the timings as a sample only. Require a complete run
on the integrated branch. The live browser test must wait for the exact
tag detail and saved release before continuing. Drop an acknowledgement
after the real upload commits, then compare the two receipts and bytes.

Before the distribution implementation, Waitress accepted a chunked
upload of 1 MiB through the size filter and the old host returned 404.
At 16 MiB it returned 413. The live distribution check first stopped at
the old CLI's unknown tag command. Repeat with integrated clients.
The expected result is 200 for 16 MiB at each authorized binary POST,
413 for an extra byte and no change to ordinary JSON limits.

On the automation host bubblewrap 0.13.1 rejected --disable-userns when
combined only with --unshare-all. Explicit --unshare-user in addition
to --unshare-all passed. Verify this combination on the runner before
starting any job. Do not fall back to invoking a job on the host.

The first upgrade run used a token revoked by the test itself. The
compatibility check now uses the last issued owner token. An earlier
revision of migration 0007 existed on the development branch only.
Use a fresh test database or a pre-0007 backup with the final migration.

On the pre-merge host a competing push succeeded after SIGKILL while
the previous Git writer remained alive. The Linux regression test holds
the receive input open with a FIFO, checks the actual receive-pack child
and restarts the host against the same private installation. It must
reject a second push until the original writer exits. This Git build
launches git-http-backend through an extra dispatcher, so the harness
checks descendants in the specific writer process group.

In the Stage 4 session probe an expression index using Django’s SHA256
worked through Django but broke a standalone SQLite integrity check.
A unique nullable digest column on django_session passed the same
check. Django 5.2.20 preserved it on save, rotation removed the old
lookup, and dropping the index and column preserved the new session.
SQLite 3.50.4 used the index in the query plan.

Context7 reported an exhausted quota during CLI implementation. The
worker checked the installed Python source. The 23 loopback CLI tests
passed and the parent reran the original non-browser acceptance workflow
using CLI f43427f with the baseline server. Push, fetch, browsing, review,
replay, revocation and restore passed. The CLI can land first because
existing operations still work without the new server endpoints.

Context7 still reported an exhausted quota for Git during discovery
planning. Tested Git 2.56.1 locally with disposable repositories. Against
an empty file, git grep --no-index -E returned 1 for valid patterns and
128 with a pattern diagnostic for an unmatched bracket. An operational
Git failure can also return 128. Keep syntax rejection distinct from a
failed validation process.

A pack built from captured head and tag OIDs with pack-objects --stdout
--revs exceeded a 1 KiB index-pack --max-input-size limit and passed
with 64 MiB. After installing both branches and the annotated tag with
update-ref --stdin, strict fsck passed with the source moved away. No
hardlinks or alternates were present. An empty source also passed and
kept main as its unborn HEAD. This checks Git plumbing only. The worker
must still bound producer output, time and staging, then test authorization,
publication and recovery in the application.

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

## Full implementation boundary

The user confirmed all feature areas on December 12. The local workflow
above is the first dependency, and work continues through the inventory.
Keep new repositories private by default. Implement public visibility,
deployment support and opt-in integrations without publishing data,
deploying a server, or invoking live third-party systems. Verify against
disposable installations and controlled receivers. Keep test runner code
isolated from host credentials and application data.

### Delivery sequence

Each stage uses Astra architecture and frontend design, a council decision,
isolated Astra workers and Sol verification. Use the same JSON operations
for both clients. After each stage record the actual contract, migration
and evidence here. Keep at most three simultaneous delegates.

1. **Collaboration** covers a branch search, linked issues, line discussions
   and the inbox as specified above.
2. **Identity and public hosting** adds explicit publication, anonymous
   read-only pages and Git clone, restricted writes, team grants, scoped
   tokens, account recovery, membership and audit history. Support a
   configured HTTPS origin while keeping local defaults. Verify private
   repositories remain hidden via every client and indirect lookup.
3. **Discovery and contribution** adds profiles and contributions, stars,
   project discovery, fork provenance, preserved links on rename, fork and
   remote setup, project triage, activity feed, search across visible
   repositories, regex and symbol navigation. Verify visibility changes
   propagate to profiles, fork links, search and clones.
4. **Review to merge** adds review decisions pinned to tips, close/reopen,
   check status and merge policy, verified merge and squash, queue and
   recovery. Check actual Git trees, concurrent pushes, conflicts, stale
   approvals and interrupted publication. Never infer success from SQL alone.
5. **Artifacts and distribution** covers authenticated issue and review
   attachments, release notes and downloads, package publishing, private
   retrieval and provenance. Verify access at download and restored bytes.
6. **Automation and integrations** adds isolated jobs with explicit
   triggers, reusable workflows, schedules, status and searchable logs,
   external API dispatch, scoped webhook subscriptions, signed delivery
   with retries, and repository controls for automation. Verify permitted
   events, denied access, timeout, cleanup and replay with local fixtures.
7. **Developer tooling** covers account selection, credential diagnostics,
   clone, PR checkout, browse and push shortcuts, general API commands,
   pagination, field selection, machine-readable documentation, limits and
   retry behavior. Exercise scripts with more than one identity, private
   data and renamed remotes. Check browser compatibility and failure states
   across the integrated product.

Track [Firstpick’s additional requests](../../docs/github-research/firstpick-feedback.md)
alongside the original inventory. Include separate tags and releases in
distribution (F8) and opt-in review agents through APIs and subscription
tools in integrations (F5). Cover repository and star filters, profile
pins, home, personalized discovery, the 15 most recently changed
repositories and README placement in the next discovery design pass
(F1–F4, F6–F7). These preferences arrived after the first discovery
implementation. Keep their checks separate from that completed work.

The [inventory](../../docs/research-gaps.md) is the coverage checklist.
Service pricing, vendor support quality, community size and past outages
are evidence for design choices, not independently reproducible features.

## Collaboration council

Astra reviewed 01bfb1c and scored 8/10. Accepted both search cases. Code
can return path_not_found without a tip, so refresh the branch list after
that error. A short match can fit the grep budget even when a complete
blob exceeds the preview limit. Preserve a route back to the result.

Opus scored 7/10. Accepted the missing examples, upgrade check and Code
line target. The populated 0001 test passed before the new migrations.
Run it again after integration with the restore test. Accepted explicit
search refinement on 413. Kept the two intentional issue list defaults.
A person comparing lists can select All. This difference is visible and
reversible, risks no saved data and requires no production change. The
state filter addresses it on each visit without changing script output.

Neon scored 7/10. Accepted all four clarifications. The existing fields
helper enforces exact keys, so issue filters belong in the clients and
only the inbox cursor is optional. Defined errors for relationship targets
and unsupported text, blank excerpts and inverse links. The current write
hook can retain an old payload and Files unmounts on revision changes.
Scope retries to the original operation and keep drafts above Files.

## Platform design after collaboration

The second pair of Astra plans covers the expanded scope. Preserve the
stable repository ID, current typography and keyboard navigation. Extend
the same Django application and JSON operations. Keep database writes
short. Use explicit management commands for background work, with durable
records, bounded execution and recovery after interruption.

- In access.py carry the principal and credential restrictions through
  every decision. Intersect current direct and team grants with token
  limits. Invalid credentials never fall back to public access. Permit
  guests to read only designated public resources. Keep old tokens working.
  Keep login return paths local. Require an explicitly trusted HTTPS origin
  for remote use, with loopback-only defaults. Private creation and explicit
  publication preview belong in Settings. Account manages credentials and
  recovery. Recheck rights even when replaying a receipt. Store no secret
  in receipts or logs. Test revocation against every indirect surface.
- Give Explore, contributor profiles, Activity and Inbox distinct routes.
  Filter before computing counts, sorting or paging. Reserve old names,
  resolve aliases against current permissions and keep independent fork
  objects. Protect private origins from publication through a fork.
  Make search coverage visible. Allow moving project items by keyboard.
- Show decisions, blockers and candidate commits in Discussion. Serialize
  receive-pack and merge publication per repository. Guard protected refs
  on both paths. Prepare a candidate outside SQL, record intent and use
  a Git ref transaction to check both tips and write durable evidence.
  Verify tree and parents before finalizing. Reconcile interrupted intents
  before another writer proceeds. Queued changes cannot reuse stale reviews.
- Keep immutable uploads outside the web root. Publish verified bytes
  atomically and bind to a discussion or version with source and digest.
  Allow retry of one failed upload. Offer credential-free install examples.
- Add Runs next to Code, Issues and Pull requests. Group Projects, Releases,
  Packages and Settings under secondary navigation. Show trigger, revision,
  status and searchable logs per run. Isolate execution with resource
  limits and no default network, host state or secrets. Fail closed when
  unavailable. Dispatch durable events with deduplication and bounded
  retries. Limit signed delivery to authorized destinations. Show attempts
  in Settings. Check credentials again before each delivery.
- Extend the CLI and web schema together. Keep existing calls compatible
  and expose explicit pagination and field selection. Verify account choice
  and Git access independently. Preserve return links and protect drafts
  through narrow layouts, long names and slow requests.

Round 2 on a320a12 cleared collaboration with Astra 9/10, Neon 9/10 and
Opus 8/10. Accepted the need to open the pre-upgrade backup with the
previous backend and exercise the new tables after upgrading. The original
acceptance script already reopens a post-upgrade backup. tests/upgrade.py
now accepts the path to the previous backend for rollback verification.
Keep access in the shared helper as proposed. No separate bypass is needed.

The parent verified the baseline upgrade before extending the check. The
expanded acceptance test rejected the baseline at the missing search
command. Three isolated Astra implementations started from ac01732.
The [identity proposal](../../docs/identity.md) awaits review against the
integrated collaboration implementation before its workers start.

## Integrated collaboration server and CLI

CLI f43427f and backend 6dcbca5 are integrated at 912361b. The worker
suites passed 23 CLI and 44 Django tests. Migration 0002 is additive.
The parent ran the populated upgrade against this server, opened the
original backup with backend 337c733, and ran the live CLI acceptance
workflow. The original retry created no inbox event. A new issue and
thread created one event each. Real Git confirmed distinct line excerpts
and a historical reply after a push. Revoking a grant hid the inbox and
denied both direct access and replay. Restoring the upgraded installation
preserved discussions and links.

The shared contract is implemented through api.endpoint and access.py.
Use collaboration.submission and record for new replayable SQL operations.
Use inbox.notices for recipient reads. The visibility change must handle
every reauthorization inside reviews.submit and threads.threads, plus
the Grant.Role.READER checks in the existing API, without granting
visitors any member action. The CLI validates response shapes in
gp_response.py before applying local filters.

## Collaboration server review

Sol examined the integrated backend and CLI at 912361b. Accepted and
reproduced all three findings.

- A retry could return a saved thread when membership was revoked during
  request parsing. 74c7fde checks access and reads the receipt atomically.
- Git can return descendants of a missing branch. 29984b0 compares raw
  names before decoding so an unrelated invalid name cannot mask that miss.
- Direct database writes bypassed the API's same-repository relationship
  checks. 6ecd44e adds reversible SQLite triggers in 0003 and tests inserts,
  edge updates and repository changes. Preserve those triggers if later
  migrations rebuild the issue or pull tables.

At 6ecd44e all 47 Django and 23 CLI tests passed. Reversing and reapplying
0003, checking migration drift, opening the backup with 337c733, upgrading
populated data and running the live Git and CLI acceptance checks passed.
Context7 was out of quota for the migration. The installed Django RunSQL
implementation and actual migration commands verified the behavior.

The fresh Sol recheck confirmed the first two fixes and identified SQLite
replacement as a remaining transfer path. Accepted after reproducing it on
both issue and pull IDs. ba8695f adds migration 0004. The regression now
rejects replacement and ID changes. The parent reran the 47 Django tests,
reversed both guards to 0002 and reapplied them, verified no migration
drift, upgraded populated data, opened the pre-upgrade backup with the
original application and passed live Git and CLI acceptance. The unchanged
CLI suite result was reused. These guards protect application invariants.
Anyone with unrestricted access to the database file can still modify
the schema itself.

## Integrated collaboration clients

The web implementation 62ae8c9 landed in 88dc6e4. The parent added a
web reply and issue comment to the live scenario in a6d09c5 and checked
the exact saved bodies from Bob's CLI. The inbox row uses a notification
element. The test originally looked for a list item. The populated
upgrade now seeds the original token columns without invoking a newer
issuer against an old schema. Both the upgrade and the check opening
the backup with 337c733 passed.

Sol found three client discrepancies. The parent reproduced all three
with failing checks and accepted them.

- Back after two searches could lose the first query's revision. A return
  from an oversized preview could lose the selected line after a push.
  37a2043 retains the latest 100 query revisions and one selected excerpt
  in the open repository. Leaving it discards that memory. A fresh tab
  can repeat a search but has no private excerpt cached.
- A valid long path lost its server error and request ID in the CLI.
  21f858c lets the server check revision, path and length in order.
  Syntactically invalid relative paths still fail locally.

All 47 Django, 23 CLI, five frontend unit and 39 Chromium tests passed
across the full run and affected reruns. The final excerpt style uses
the existing code block to preserve spaces. The typecheck, build, ten
search scenarios and live cross-client acceptance passed again after
that adjustment. Browser verification covered Chromium down to 320 px.
Physical touch, native zoom, screen readers and IME input remain untested.
The merged worker branches and disposable checkouts were removed.

The Sol recheck confirmed the long-path fix and identified two remaining
history sequences. Accepted both after failing tests on 37a2043. A second
search for the same text must not replace the first visit's revision.
Opening a second large result must not erase the first excerpt. Keep up
to 100 visits by navigation key and 16 excerpts by exact selection in
repository memory. Each excerpt may reach the 512 KiB search limit.
Both regressions passed on the updated build, along with all 40 Chromium
tests, five unit tests, typecheck and the live browser and CLI workflow.
The server and CLI inputs were unchanged. No third review was run.

## Identity implementation boundary

Review [identity and public access](../../docs/identity.md) and the
[examples](../../docs/fixtures/identity.json) against the integrated
collaboration code. The original membership-only API remains the default
for private repositories. Stage 2 requires updating every role check,
including thread and review retries and Git discovery. Preserve the
existing CLI commands and private local setup. Test an old token
through upgrade, publication and unpublishing with existing comments,
and use disposable credentials for scoped and recovery cases.

## Identity council

Astra scored the initial contract at 9be8658 7/10. Accepted all four
findings after checking access.py, reviews.submit, threads.authorized_replay,
the CLI validators and operator commands. A scoped reader and a commenting
reader need distinct capabilities. The first PR replay precedes the write
transaction and must revalidate credentials. Use a unique issuance UUID
because repository and scope alone do not distinguish two pending token
responses. Page direct grants and active tokens so legacy sets above
1,000 can be administered and reduced.

For HTTPS verification, the parent started an isolated Nginx 1.30.9
listener with a one-day OpenSSL certificate for localhost. A TLS client
trusted that certificate for one request and verified the exact Host
with a non-default port. The process and temporary directory were removed.
Context7 reported an exhausted quota. Local help, the Nginx configuration
test and the request verified the test setup. Backend and CLI behavior
through that proxy still require integration testing.

Opus scored 9be8658 7/10. Accepted all six points. Token paging was
already in 67ef398. The restored 337c733 copy accepted a token revoked
on the upgraded server. The regression in b41990c verifies that reapplying
revocation and changing the password invalidate that token, the password
and the session while preserving the review. The original server has no
recovery command. Replace recovery codes only on versions that have them.
Use a fixed set of keyed, one-minute throttle buckets because forwarded
addresses are untrusted. Document the temporary lockout trade-off.

The remaining clarifications affect real use of a fresh HTTPS installation,
the first account change and sign-in from a public link. Misunderstood
origins or payloads can block login and hide a successful token issuance.
Errors are visible, but a lost response may leave an unrecognized active
token. Each client encounters these paths before any integration check
can catch a mismatch. The small edits stay in the same two design files,
add no production lines or dependencies and preserve old client behavior.
Explicit settings, error codes and test examples settle those questions.
The audit strings remain display text. A disposable Python 3.13 HTTPS
client rejected an untrusted local certificate and succeeded after
setting SSL_CERT_FILE for that process. Context7 was still out of quota.
The local Django 5.2.20 code and the restore test verified password rotation.

Neon scored 9be8658 6/10. Accepted the six areas of concern. Token paging,
issuance metadata, credential response examples and CLI trust settings
already landed. The remaining changes define the order of credential
checks, orphaned token revocation, signed-out routing, access loss,
team sorting, audit bounds and anonymous command coverage. Preserve the
existing 401 for bad explicit credentials. A valid bearer still cannot
perform a session-only change. Accept explicit HTTPS port 443 and normalize
it away because the browser also omits it in the default origin. Check
both spellings and reject other ports. This resolves the disagreement
over rejecting :443 in the configuration.

Integrate the Stage 2 backend first, then the clients. The updated shared
repository examples include the four access booleans and visibility.
Client tests that previously changed only the role must now provide the
matching booleans. Keep membership queries separate from public reads in
the inbox. Omit REMOTE_USER for guest Git reads. Test that the CLI can
report a structured denial without a token. The parent owns the combined
tests, including the restored credential check and a local TLS proxy.

Round 2 at 0a2e846 cleared Astra's four concerns at 9/10. The parent
extended the original-schema fixture to cover 1,001 direct grants and
1,001 owner tokens. Counts, foreign keys, first and last credentials,
reader and writer access and rollback with 337c733 passed on Stage 1.
After integrating Stage 2, check the access cursor, all token pages,
revocation of an older token and the rule against increasing an excess set.

Opus approved the same design at 8.5/10 and Neon at 9/10 in round 2.
All three agreed to proceed. Treat the audit fixture as an independent
response example. It tests display of nullable actors and does not seed
or reconstruct access state. Expanding its event history would not change
a user workflow. Keep the existing optional rollback argument so a source
archive can run the suite without Git history. The parent runs that check
explicitly against 337c733 when testing migrations. No public deployment
or third-party delivery is part of verification.

The three Stage 2 Astra worktrees started at d784b63. The parent's
additional checks intentionally rejected Stage 1 at the absent access
endpoint, repository visibility field and explore command. Run the
populated upgrade after backend integration, then the combined acceptance
and tests/https_origin.py after integrating the CLI. The latter needs
Nginx and OpenSSL and does not alter system trust. Context7 was out of
quota for the session test. The installed Python 3.13 cookie handler
and a successful test login verified cookie handling.

## Discovery proposal

The [Stage 3 draft](../../docs/discovery.md) expands the approved sequence
into specific routes and [response examples](../../docs/fixtures/discovery.json).
It awaits review after Stage 2 integration. Start new forks private and
require a public source. A published repository may already have been
cloned when an owner changes visibility. Hide its provenance if a reader
loses access, and never publish private history through the fork endpoint.

## Integrated identity backend and CLI

Backend a0a77e8 and CLI 5798f1d reached feat/research-workflows at 45e47fa.
The worker checks covered 78 Django and 40 CLI cases. Both disposable
checkouts and branches were removed after verifying their merged trees.
The parent ran these checks on the combined code without a browser.

- The populated upgrade paged and reduced 1,001 direct grants and 1,001
  owner tokens. Backend 337c733 reopened the original backup. Revoking
  tokens and changing the password invalidated the restored credentials.
  Migration 0005 blocks reversal when scoped tokens would gain privileges.
- Git and the CLI preserved private defaults, replay and historical review
  anchors. Guest clone, unpublishing, team rights, scoped token downgrade,
  operator audit and single-use recovery passed.
- The client rejected an untrusted certificate on the loopback proxy
  and the server rejected a wrong Host. A 2 MiB authenticated push with a
  64 KiB post buffer matched the subsequent guest clone after publication.
  Secure cookies, CSRF and HTTPS clone URLs passed.

Use access.repositories for lists, authorized for targeted reads and
reauthorize inside write transactions. Keep separate membership and
public queries. The four permission booleans distinguish a reader with
a read-only token from a commenting reader. The CLI checks the exact
owner/name before submitting a visibility change. A stale confirmation
fails locally with usage and the API independently rejects it with
invalid_input. The web integration and independent review are pending.

## Identity server review

Sol's three findings at 45e47fa reproduced against SQLite and Django.
Require a current credential and grant in the same admission query.
Allow removing inactive users from direct grants, teams and pending
requests without enabling new grants. Preserve Django CSRF checks.

The low-impact Referer finding passes the repair gate.

1. A session client sends a secure Referer with explicit port 443 and no Origin.
2. The server rejects sign-in despite a valid CSRF token.
3. Retrying fails until the client changes its headers. No data is lost.
4. The user sees a generic CSRF error.
5. A small change to the existing origin check suffices, within the 2,522-line server diff. No new dependency.
6. The client combination is uncommon but blocks every affected write.
7. The origin check already handles this equivalence for Origin only.
8. Limit normalization to the configured HTTPS authority. Reject wrong ports and missing tokens in tests.
9. A clearer message cannot fix a client that always sends the explicit port.

All three regressions failed before the fixes. The 81 Django cases,
CLI acceptance, populated upgrade, 337c733 rollback and TLS proxy test
passed after cd33b39, 81752d1 and 52227de. Sol's second review confirmed
the Git admission and inactive-account fixes. It found the HTTPS fallback
still rejected mixed-case hosts and a query with an empty path. Both
variants failed in Django before normalizing the Referer authority with
the same parser used for Host. All five origin tests and the TLS proxy
then passed. Rerun the full suite with the integrated frontend.

The headless check at 9990249 passed the existing private flows against
the old web build and the new server. It failed at Explore because that
build sent anonymous visitors to sign-in. The extended test compares the
owner's active tokens through the CLI before and after the web client
loses an issuance response, finds its matching ID and revokes the token.

## Integrated identity clients

Web commit c069318 reached the task branch at 43123c4. The merged
checkout and branch were removed. Chromium exercised the real server
from separate visitor and owner sessions. The guest lost the discussion
on unpublishing. After republication a visitor requested access, gained
reader rights and saved a draft in memory. Removing the grant cleared
the draft while keeping public replies readable. A lost issuance response
left one identifiable token. The owner revoked it and the CLI confirmed
the original token list.

Both Sol reviews are complete. All five initial client cases failed
before repair. The CLI accepts the omitted default port only on loopback
port 80. The browser handles server-issued UUID variants and recognized
login return paths, protects PR drafts during permission checks and
refreshes memberships when paging tokens. Sol's recheck found that rapid
Back navigation could still show stale names and a downgraded scope picker
could submit Write while displaying Read. Both cases failed in Chromium
before dc33f15 and passed afterwards.

The combined suite passed at a58158b. Reused its 81 backend and 41 CLI
tests and populated upgrade. After dc33f15, frontend typecheck, production
build, 9 unit tests, 59 Chromium cases and live acceptance passed. HTTPS
and 337c733 restore ran separately. Inspected mobile Explore, desktop
Account and Settings. Native zoom, physical touch, assistive technology
and password manager behavior remain unverified. Vite reported dependency
directives and a 501 kB bundle. The project Ruff configuration passed.
Ruff 0.17.7 defaults separately reported 61 CLI warnings, the same as
on the integrated worker version. Avoid unrelated formatting rewrites.

## Discovery implementation boundaries

Astra's architecture and frontend planners checked the discovery draft
against 43123c4. Use the [revised contract](../../docs/discovery.md) and
[fixtures](../../docs/fixtures/discovery.json) for council review. The
parent owns live Git, cross-client, migration and restore tests. Isolate
server, CLI and web work in the same three directories as before.

- Backend owns the migration after 0005. Preserve the original twelve
  relationship triggers by name and SQL and verify new guards separately.
  Use a single namespace for new repositories, permanent aliases and
  pending fork reservations. Verify a retry after filesystem publication
  but before SQL commit. Backfill activity from authored rows, including
  activity with no inbox recipient. Exercise tied timestamps and board
  ownership on direct database changes.
- Both clients must preserve guest and scoped Repo variants, request
  IDs and new error cases. The web uses the existing design and the
  frontend-design skill. Keep filters, return links and keyboard focus
  across navigation. Test downgrades and revocation during delayed reads.
  The CLI validates mixed search pages independently of inbox ordering.
  A blank regex hit is a valid result. Neither client executes the query.
- Exercise two renames, permissions on old remotes, an independent fork,
  project replay, hidden provenance and access-filtered activity across
  all three interfaces. Run the combined suite before closing the stage.

## Discovery council

Round 1 at 243745b. Accepted both Astra findings (7/10). The current
useWrite keeps request IDs only in component state. Losing that state
would leave a failed fork's name permanently reserved. Account now has
a proposed owner-only pending list. Retry with the saved original ID,
or confirm the target name to cancel under the same lock. Test restart,
loss of source access and replay after name reuse.

The same set of public repository IDs can hide a private interval during
a search. Carry a visibility version from the authorized selection through
the final access check for each scanned repository, including a single
explicit target. Discard results on any change. Use the same version
for a fork copy. No SQL transaction should span Git work.

Opus agreed conditionally at 7.5/10 and recognized the pending fork and
visibility fixes. Accepted the remaining decisions before dispatch.

- A real Git grep result of 522,298 bytes fit the raw cap. Five rows
  containing repeated U+0001 produced 15,669,219 bytes in Django JSON.
  With the 1.5 MiB encoded row cap the same window produced 1,614 bytes
  and retained its cursor. The emoji case still fit at 7,835,619 bytes.
  Verify a mixed page with good rows and an oversized row.
- Use the tested pack-objects, index-pack and update-ref sequence.
  Allow three seconds for the lock. Pack overflow gets 413 with recovery
  through cancellation. Keep 503 for transient failures.
- Stage 2 treats unfinished rows as resumable and accepts an existing
  bare directory. Guard reversal before dropping aliases, fork state or
  authored discovery data. Test the guard and an offline backup restore.
- Resolve tied timestamps by the six source kinds in contract order.
  Use repositories for profile counts and projects for boards. Judge
  fork eligibility by the repository being copied. Explain permanent
  name reservations before renaming. Distinguish invalid patterns from
  process failures and non-UTF-8 matches from truncated results.

Neon scored the initial draft 7.5/10. Accepted the query limits and
rename audit format. The current CLI rejected a 262-character subject
with the owner repeated and accepted 132 characters with both names.
Test the longest valid names and a no-op rename. Explore accepts internal
spaces literally. Symbols use ASCII letters, digits and underscores,
with a letter or underscore first. Test invalid queries on an empty host.

Accepted the fork recovery finding. Keep the reservation after a failed
copy, including 403, 404 and 413. The original proposal to release it
implicitly assumed no account recovery page. The owner can now cancel
under the publication lock without access to the source or the original
client state. Return 503 after a private interval ending in public.

For the two client clarifications, checked the following before dispatch.

1. Scoped users inspect existing stars. Account holders edit their bio
   and cancel pending forks.
2. Rejecting a valid response blocks inspection. An issuance error on
   a profile save sends users to the wrong recovery flow.
3. Both are reversible client errors.
4. Both are visible, though the credential message would mislead users.
5. One example and a few lines of contract wording within the reviewed
   files. No production changes or dependencies in this review.
6. All scoped reads must support these flags. Profile failures are rarer.
7. The client currently maps every account error to a credential message.
   Authentication alone cannot tell whether a token can star.
8. Credential routes retain their existing protections.
9. Include a scoped social example and specify normal request errors on
   the new account routes. Exercise both cases in the client tests.

Round 2 at 283006f. Astra (9/10) and Opus (8.5/10) agreed to proceed.
The upgrade setup in dc88386 passed against Stage 2 with the 337c733
restore. All six source kinds share a timestamp with no inbox rows.
The test captures the twelve existing SQLite guards before migrating.

Tested the ten-second copy allowance with the Stage 2 Git supervisor on
this host. A disposable bare source held 2,018 packed objects and 36
loose objects after twelve small pushes. Two transfers produced 66,204,357
and 66,254,772 bytes. Capturing refs, initializing a new target, packing,
indexing, installing and comparing refs and running strict fsck took
1.784 and 1.792 seconds total respectively. This measures warm local Git
plumbing. It excludes lock contention, HTTP and publication. Keep the
deadline and cancellation path. Verify the actual fork endpoint as well.

Opus also raised the possibility of repeated retries after overflow.

1. An owner can revisit a pending fork after a 413 and retry manually.
2. They lose time but can cancel and reuse the name.
3. The retry is reversible.
4. The 413 explicitly recommends cancellation.
5. Storing a failure reason would add a field and change both clients.
6. This only affects oversized sources after a second deliberate attempt.
7. The transfer cap prevents publication and automatic retry is excluded.
8. A saved failure could outlive a change to the source refs.
9. Keep the cancellation guidance and defer persistent failure reasons.

For the worker briefs, use the valid regex control because Git stderr is
discarded. In the hidden_source fixture the requested repository is private
and readable. In public_fork_hidden_source it is public. Both hide their
parent. In a pending reservation the source is the repository being copied.

Neon agreed at 9/10. The contract at 283006f received all three approvals.
Three Astra workers started at cecb32c. The server must check the caller's
reservation before waiting on its lock and recheck inside. The CLI needs
to distinguish a cancellation target from an ordinary repository when
offering permission help. The web client keeps the pending fork cursor
separate from the token cursor.

The parent added cross-client acceptance at 8cf4b06. Before integration,
the restore script stopped at the absent 0006 migration. The live test
passed the earlier flows through credential recovery and stopped at the
first missing profile command. Ruff, Prettier, shell and JavaScript syntax
checks passed. Run the following after integration.

- Run scripts/check-restore.sh to open both earlier backups and check
  activity order, the clean downgrade and the refusal after rename.
- Run tests/acceptance.py with --large-fork to check the live pack cap,
  hidden-source cancellation after restart and replay after name reuse.
- Run the complete suite and HTTPS check. Verify the new browser locators
  against the integrated controls and inspect desktop and phone captures.
- Ask independent Sol reviewers to check server and clients before
  closing discovery. Record accepted findings and focused verification.

## Discovery integration

CLI 7e62b9d landed at a89362a and backend 9697d2e at 76295c6.
The parent verified each worker's exact tree and removed its clean
merged worktree and local branch. The new CLI passed the Stage 2
acceptance flow and HTTPS check against the previous backend.

On 76295c6 both earlier servers opened their backups. A clean reverse
and reapplication retained the twelve guards and the six tied activity
records. The server refused a reverse after rename and still resolved the
alias with the same history. The live CLI and Git run passed two renames,
permissions, fork independence, board replay, attribution, stars, recovery,
regex, definition matching and paging past an oversized JSON row.
An approximately 63 MiB fork completed in 2.71 seconds through the CLI.
A second push brought the source over the pack limit. The fork stayed
unpublished. After restart and loss of access to the source the owner
cancelled, reused the name and replayed the old operations safely.
HTTPS, Host, CSRF, secure cookies and authenticated Git passed again.
Browser verification and both Sol dispositions remain open.

## Review to merge feasibility

Context7 reported its monthly quota again. With Git 2.56.1, two branches
adding separate files produced the expected three-file tree including
their common file. Using that tree, commit-tree produced the exact two
parents for a merge and the base alone for a squash. A conflicting pair
gave merge-tree exit 1 despite writing a tree ID to stdout. Check status
before using any output. With update-ref --stdin, a stale source check
left the target and evidence refs untouched. With current tips the target
and evidence refs both resolved to the intended commit. A disposable
receive-pack configured with receive.hideRefs rejected direct changes to
main and the evidence namespace and allowed mainline. This probe used
local Git. Verify protection through smart HTTP and aliases separately.

## Discovery server review

Sol found two ordinary search defects and three data integrity defects
at 76295c6. Accepted all five. Git accepted literal braces and backslashes
inside bracket expressions that the API rejected. The definition filter
selected run$suffix while missing generators and abstract classes. Direct
SQL could move a comment so a guest saw a private title, retarget a
permanent alias or reset a visibility version by replacing a repository.
The last three required direct writes outside the API.

All five cases failed in focused tests before d9ea9a5. Updated the
unreleased 0006 migration before distribution. Tested fresh installs
and upgrades from 0001 and 0005. A development database already migrated
with the intermediate 0006 would not receive the new triggers by running
migrate again. Use a fresh disposable installation for these tests.

The 109 Django tests, migration drift, Ruff and both restore checks passed.
A fresh Sol recheck ran 17 affected tests and closed all five findings.

## Review to merge architecture

The Astra architecture planner proposed the [publication design](../../docs/landing.md)
against the integrated Stage 3 server. Use one operation for immediate
and queued merges with independent per-PR squash evidence. Recheck the
same session or token at admission. A changed comparison requires explicit
review of the new pair. Keep the current discussion, activity and inbox
contracts intact. Coordinate the board lifecycle display with the clients
because the Stage 3 card validator accepts only open for pull requests.
Frontend design, the wire contract and council agreement precede dispatch.

The Stage 4 frontend planner recommends one Review and merge tab,
independent of the file list. Keep the patch as the default. Show all
blockers first and separate the receipt, verified result and current
reachability. Verify the draft against the Stage 3 web changes before
council review. The draft API, CLI commands and examples are in
[landing.md](../../docs/landing.md) and [landing.json](../../docs/fixtures/landing.json).

After the backend fixes, the CLI, Git, HTTPS and large-fork checks passed
again. The second 63 MiB transfer took 8.26 seconds end to end. The
variation from 2.71 seconds means the earlier warm Git timings cannot
predict whether every repository will fit the deadline. Keep cancellation
available after a timeout.

## Discovery client review

Integrated the Astra web work at 275f5f4. Sol reproduced a lost project
destination after a failed refresh, a clone without a checkout on a
topic-only fork and a disclosure missing its visible name. Accept all
three. The board regression returned Planned while disabled instead of
Active. The CLI test confirmed the missing branch read. Keep the JSON
receipt independent of follow-up reads.

Mobile disclosure assessment

1. A phone user opens Projects and closes the navigation menu.
2. Voice commands using the visible label can miss the button.
3. The user can recover by finding the generic menu label.
4. The mismatch is audible to a screen reader user.
5. One shared button attribute covers both menus without a new dependency.
6. Every active destination in the collapsed menus is affected.
7. Existing keyboard checks verify focus but omit the active name.
8. Keeping the menu name after the active label preserves its meaning.
9. Including both labels directly is the smallest change.

The second Sol review at 48c5fc8 found two remaining edge cases. Both
failed in new tests. The CLI now keeps the plain clone and authorized
upstream instructions when branch enumeration fails. The board tracks
unsaved destinations by card, even if another writer moves that card
while the board is offline. Acknowledging a replay clears the submitted
choice without changing any other draft. No third review round.

The full check passed 109 Django, 60 CLI, 12 web unit and 77 headless
Chromium tests, the populated upgrade and the live browser flow. After
the final fixes the affected 20 CLI and 19 Chromium scenarios passed,
including a new case in each suite. Reused unaffected checks. Typecheck,
build, Ruff and formatting passed. The live test passed again with Git
advancing main while a guest viewed a search hit. Returning showed the
new revision. Keyboard focus followed the moved card, and the CLI saw
the saved position. Inspected desktop and 320px captures. Native zoom,
screen readers and physical touch remain unverified.

## Review to merge council preparation

Checked the draft against the integrated client's review tabs, leave
warning, project state and picker. Keep the new tab independent of the
comparison and opt into lifecycle on the two existing project reads.
Distinguish a direct attempt interrupted before intent from a queued one
waiting on the operator. The former needs a fresh submission. Review
the draft and fixtures with all three council members before coding.

A local Git 2.56.1 smart HTTP probe verified the lock lifetime. The first
probe timed out while inspecting only the immediate child. The Git client
starts git-http-backend, which then starts receive-pack. With pass_fds
all three processes held the repository lock descriptor. After the caller
closed its copy, a separate nonblocking flock failed until the RPC finished,
then succeeded. Close the descriptor on exit. Explicit unlocking on the
shared open file description could release it for a surviving child.
Repeat with the production supervisor and a real push during integration.


## Review to merge council

Astra blocked dispatch at 931b7cb with five findings. Accepted all five.
New clients fall back to the older board reads only for invalid input.
Protect branch names and PR numbers in SQL. Keep the writer lock through
the Git child process. Reauthenticate the original session or credential
at dispatch and before publication. Recheck access and visibility for
mixed Git and SQL reads.

A disposable update-ref process received SIGKILL after Git acknowledged
prepare. The base remained unchanged and neither evidence ref existed.
Git left five locks on HEAD, both branch refs and both evidence refs.
Treat these locks as an operator recovery case. This was a plumbing
probe. Full HTTP crash tests remain part of the integration checks.

Neon also blocked dispatch at 931b7cb. Accepted the five client concerns.
Policy reads require owner privileges and can list rules for missing
branches. A policy write returns an acknowledgement. Keep permission
refresh separate from a confirmed downgrade. Preserve uncertain request
IDs across refresh and distinguish an explicit recovery refusal from a
transport failure. Use the reserved Git namespace and time limits in
the contract. The new PR creation response reports the original open
state on replay. Both project reads opt into lifecycle and fall back on
the documented error. Place attempt history and ID lookup in the merge
tab. Compare trees for an empty change even when file preview overflows.

Integrate the backend first. Preserve the existing client behavior with
the updated server and test new clients against the previous version.
The backend worker owns the migration and real Git tests, including
lock inheritance and prepared transactions. The web worker uses the last
confirmed repository in Review and tests retry and downgrade separately.
The CLI worker covers policy listing, project state and recovery errors.
The parent owns shared fixtures, cross-version checks, live clients,
alias pushes, interruption, upgrade and offline restore.

Checked all 31 example groups for consistent PR state, role flags, empty
vote bodies, policy reads, project targets and ordered commit parents.
With the new shared Pull examples the existing CLI passed 61 tests and
the frontend passed typecheck, 12 unit tests, build and 78 Chromium
scenarios. These checks establish fixture compatibility only.

Opus raised four blockers at 931b7cb. Accepted the protected branch,
lifecycle, credential and downgrade concerns. Use the session digest
lookup above and plain token metadata with exactly one credential per
active attempt. Migration 0007 checks for existing refs before changing
schema. Give every PR a lifecycle row by trigger and refuse reversal when
any history, changed policy version or noninitial lifecycle exists.

A smart HTTP test used three fresh bare repositories each with a single
main branch and 65 MiB of random history. A first topic push with one small
file sent 453 bytes normally. Hiding main during discovery raised that to
68,178,870 bytes and hit the 64 MiB limit. Advertising main while applying
receive.hideRefs only during the POST restored the 453-byte transfer and
rejected a direct update to main. Use Git’s own receive checks. Verify
again with the production transport and authentication.

Use the backend test harness to interrupt publication at controlled
boundaries with real SQLite and Git, including before and after the ref
transaction and before SQL completion. Keep interruption controls out of
the production server. The parent checks recovery from prepared states
with the management command, a stalled receive across restart, and an
offline 931b7cb backup with missing branch and reserved ref cases. Extend
scripts/check-restore.sh alongside tests/upgrade.py. Old board clients
will display open on every PR until upgraded.

The restore suite now opens a third offline backup with the discovery
release at 931b7cb. The test removes the source branch, preserves a
packed ref at refs/git-platform/merges/1/result and adds an active PR
card through the old application. All three releases read their backups.
The old discovery client retained the discussion, reported a missing
comparison and showed the card in Active. Once 0007 exists, verify
migration refusal on a separate copy with that ref and successful
upgrade after removing it from only the disposable test copy.

Astra approved the revised design. Opus approved subject to a timing
check on a long history. Added that check to the integration plan.

Git 2.56.1 fast-import built a linear history with 100,000 commits
changing one file, 300,000 packed objects in total. For each first topic
push the loopback smart HTTP test created a fresh local bare clone with
only main. It read the request before taking a file lock and passed the
descriptor to git http-backend. Each run verified the exact topic and
unchanged main. Three protected and three unprotected pushes alternated
for each payload. A one-file change sent 452 bytes. Protected lock times
were 7.8–10.2 ms against 8.8–10.3 ms unprotected. Adding 256 files sent
11,252 bytes. Protected lock times were 24.9–31.4 ms against 25.3–26.0 ms
unprotected. These are local Git measurements with warm storage. Repeat
on the integrated host to include authorization and reconciliation.

Keep a schema test for the indexed session digest when upgrading Django.
A session table rebuild that drops the column would block queued browser
work. The operator command must distinguish a busy writer from an
unresolved Git update.

## Merge implementation and verification

All three council members approved the revised design at 36eff0d. Astra
went from 7 to 9, Neon from 6.5 to 9 and Opus from 7 to 8. Opus's timing
condition is part of the large-history test. The three Astra workers
started at ce4e02a. Integrate backend, CLI and web in that order.

The pre-merge authenticated control sent 457 bytes for a first topic
over 100,000 commits and 488 bytes with another 65 MiB of random history.
The entire receive handler took 14–16 ms on this host without protection.
Repeat with protection and the new lock. The handler duration provides
an upper bound on time in the lock.

The CLI worker returned 0e0e5c8 with 76 isolated tests passing. The parent
ran that CLI against the Stage 3 server before integration. The existing
non-browser acceptance run passed, including fallback for board reads,
Git, permissions, aliases, search, replay and restore.

### Manual check name validation

1. A maintainer entering Tests in a manual report can submit invalid input.
2. The generic HTTP rejection costs a round trip with an unclear correction.
3. The author can correct the name and try again.
4. The rejection is visible, the ignored browser pattern is silent.
5. Escaping one hyphen in the shared pattern requires one line in landing.ts.
6. Every browser using Unicode Sets ignores the invalid pattern on this form.
7. Server validation rejects the input without storing it.
8. Escaping the hyphen keeps the accepted language unchanged.
9. Fix the pattern directly and exercise the browser's native validation.

### Integrated merge results

Integrated 9c301cc, 0e0e5c8 and 15765aa. Two Sol reviewers checked
publication and clients independently. The fixes cover exact protection
of absent branches, database guards for lifecycle and checks, recovery
after a verification timeout, rename handling, policy draft conflicts,
approval inputs and retry status. The recheck caught two more cases.
Git's default diff missed 1,001 inexact renames that merge-tree handled.
Both operations now request a rename limit of 7,000 under the existing
deadline. An unverifiable result cannot be published. The browser keeps
a confirmed cancellation when a newer job replaces it in the summary
and the original lookup fails. Both reproductions now pass.

The combined run passed 138 Django, 76 CLI, 16 frontend unit and 97
Chromium tests. The subsequent focused runs covered 33 backend and 17
browser tests, including one new regression per suite. Restore passed
for 337c733, dc33f15 and 931b7cb. Checks included the packed ref collision,
an absent PR branch, old and new clients, local TLS with certificate
verification, a 63 MiB fork and cancellation of an oversized fork.

The integrated first push over 100,000 commits sent 456 bytes both ways.
On this machine the unprotected handler took 18.4 ms with 14.6 ms in the
lock. With protection it took 17.5 ms with 14.4 ms in the lock. Adding
65 MiB of random history sent 488 bytes and took 17.0 ms with 13.8 ms in
the lock. After SIGKILL a new server refused a competing push until the
original writer stopped. The cross-client check compared two squashes
to independent local merges, checked parent order and proved a retry
after a lost browser response produced one merge.

## Distribution design and acceptance

The merge baseline is 1b96dd9. The two Astra planning passes addressed
architecture and frontend design. The [distribution contract](../../docs/distribution.md)
and [shared examples](../../docs/fixtures/distribution.json) cover private
discussion files, separate Tags and Releases destinations, source browsing,
release assets and generic packages with a dedicated credential. The file
example contains precisely three bytes, abc without a final newline.

### Storage decision

A local Python 3.13 probe used SQLite 3.50.4, DELETE journaling, synchronous
level 2 and a five-second busy timeout. In each of three batches four
writers inserted 16 MiB each. A small discussion write started 5 ms later
and took 1.350–1.354 seconds. Each blob transaction took 208–343 ms.
Reading and verifying a file took 9.7–11.2 ms. The process peaked at
234.6 MiB. All 12 hashes and the 192.2 MiB database integrity check
passed. A constrained page count caused SQLITE_FULL and rolled back
both metadata and bytes.

With two 64 MiB files the small write took 2.65–2.95 seconds and memory
peaked at 470.7 MiB. Separate file creation with fsync and a metadata
transaction took 1.225–1.244 seconds for the competing write at four
16 MiB uploads and over five seconds at four 64 MiB uploads. Use one
SQLite commit for a file and its receipt, with 16 MiB per transfer.
This avoids a second recovery protocol. Recheck latency and memory
through the actual server with four uploads and a concurrent comment.

### Work split

1. Backend owns backend/ including migration 0008, authentication, quota
   enforcement, Git tag resolution, publication, bytes and tests. Keep
   existing requests within their original limits. Narrow the middleware
   exception to octet-stream POSTs on the four file URL patterns.
   Return binary responses
   through authenticated view handling without wrapping bytes in JSON.
   Test SQL invariants, concurrent quota enforcement, rollback on a storage
   error and a lost response. Test scoped reads, revocation, recovery,
   public visibility transitions, noncommit tags and source movement.
2. CLI owns cli/ and tests including the usage guide. Verify byte limits,
   explicit file destinations, no replacement after a race, interrupted
   transfers, redirect refusal, retry keys, JSON and terminal rendering.
3. Frontend owns frontend/ and tests. Apply frontend-design. Check keyboard
   controls, private preview lifetime, stale responses, pasted files,
   source changes, failed saves, lost responses and separate navigation
   on desktop and phones. Keep existing discussion and Account usable
   if an older server lacks an endpoint.
4. Parent owns tests/, scripts/, documentation and combined checks.
   Integrate server, CLI and web in order. Verify a populated 1b96dd9
   upgrade and restore, including a completed merge and a previous token.
   Verify backups with bytes. Use real Git for names shared by tags and
   branches, nested annotated tags, moved tags and removed sources.
   Upload from both clients. Download with guest, member, scoped and
   dedicated credentials over loopback and local HTTPS. Check visibility
   changes, retained copies, digest errors, loss of acknowledgement,
   damaged storage and the time and memory of maximum-size uploads.
   Run independent Sol reviews for storage, access and client workflows.

### Distribution design checks

The first Astra review identified two gaps. A writer could confirm a
private release, then submit it after an owner changed the audience.
Bind visibility to each publication and require fresh confirmation on
a mismatch. A file can change on disk between CLI attempts. Print the
digest before sending and require it for explicit retries. Test an
uncommitted first attempt and verify the CLI refuses changed bytes.

The restore script archived 1b96dd9, created a squash with that release
and removed the original branch on a disposable copy. Both clients
verified the squash and replayed the receipt against a migrated copy
and a separate restoration. Repeat with 0008 after integration.

Git 2.56.1 resolved a packed annotated tag pointing to another tag,
a blob and a tree. The current authenticated HTTP host accepted the
same fixture with a slash in the tag name and a same-named branch on
another commit. The live acceptance test compares the advertised tag,
its peeled commit and the branch independently before using the API.

The first Opus review identified permanent quotas and an inability to
withdraw a file. Add the offline remove_file command in backend/ with
an exact repository, file and digest check. Test an interrupted operation,
wrong repository and digest, restored quota, immutable receipts and
repeat withdrawal. Both clients must handle withdrawn metadata and
410 during download. The parent checks withdrawal and restored bytes
on separate disposable copies. Keep the server offline after a restore
until an operator has reconciled withdrawals and credential revocations.
Allow enough free space for SQLite writes and journals across repositories.
The per-repository limit cannot protect a full installation by itself.

The first Neon review clarified what each client receives. The package
download prints the nested file. Audit subjects match the response ID.
Test the 16 MiB limit on issue files, PR files, assets and packages,
including chunked transfers. Reject zero sizes before reading bytes.
Suppress unrelated repository hints for dedicated package tokens.

The web worker should pass the last confirmed repository to IssuePage
as Review already does. Use checking separately to pause actions. Test
a pending attachment across refresh, confirmed writer loss without
losing membership, guest navigation without attachment requests, and
masked errors for package credential operations.


### Distribution implementation

The council approved 701f743 for all three isolated Astra workers.
Astra went from 7.5 to 9.5, Neon from 7.5 to 9 and Opus from 8 to 8.5.
The parent acceptance checks include a private package larger than
1 MiB, private and anonymous HTTPS transfers, a changed retry file,
permission loss and a backup taken before an operator withdrawal.
Run tests/distribution.py with --load for four concurrent 16 MiB uploads
and a discussion comment. Keep the withdrawal record outside the
database so the operator can apply it again after a restore.

## Automation feasibility observations

On 13 December an isolated local test read a disposable source file,
wrote a scratch file and saw only the loopback interface. A synthetic
environment variable, the host home directory, a file outside the
source folder and the Docker socket were absent. This tests the
environment only. It does not establish resource limits or cleanup for
an actual runner. Verify those independently before enabling jobs.

Codex, Antigravity (agy) and Claude Code printed their installed help
inside a separate network namespace with an empty temporary home.
Codex supports stdin, ephemeral execution and read-only mode. Antigravity
lists print mode, a print timeout, structured input and sandbox options.
Claude Code lists print mode, explicit tool selection and disabled session
persistence. No provider received a prompt. Authentication, subscription
eligibility and API use remain unverified. Test adapters with local
fixtures and leave all external requests disabled by default.

### CLI compatibility and automation handoff

The distribution CLI worker returned 80a3ffa with 95 passing CLI tests.
The new CLI passed both non-browser acceptance installations against
the pre-distribution backend, including protected pushes, queue recovery,
aliases, permissions, issues and accounts. This allowed integrating the
CLI first at 5671f7e while the server and web work continued. The new
distribution operations still need their own integrated run.

The Astra architecture and frontend planners completed their read-only
passes. The [automation proposal](../../docs/automation.md) separates
workflow execution and merge requirements from external integrations
and local agent reviews. Preserve old manual check shapes. Latest eligible
admission wins even if an older job completes later. Use observed branch
and PR revisions for scheduled scans. A reader must see that intermediate
pushes can be skipped. Keep agent reviews advisory and user-initiated.

A Linux probe used systemd 262 in a transient user scope with inherited
slice, an eight-second runtime and a two-second stop timeout. The
pre-execution check inside the child read cpu.max as 100000 100000,
memory.max as 268435456, memory.swap.max as 0 and pids.max as 32.
Inside bubblewrap the test saw its own cgroup namespace and Python
3.14.10. A second probe used a two-second runtime and a one-second
stop timeout. The job and its child exited after two seconds, status
143, the unit was inactive and the cgroup had been removed. Check the
limits in the actual command's scope before entering the sandbox.
The parent slice alone had no cpu.max. These probes used disposable
local processes only.

Context7 still reported an exhausted quota. The planning notes link
the vendor references for noninteractive runs and API choices. Compare
them with the installed clients again when integrating. Do not assume
the local installation means an account has a paid entitlement.

### Stage 6a workflow agreement

Review [the proposed runner contract](../../docs/runs.md) and
[shared examples](../../docs/fixtures/runs.json) after distribution
integration. Keep stage 6b delivery and provider connections separate.
The backend owns migration 0009, trigger observations, job identities,
runner containment, cleanup, access and protected merge checks. The CLI
owns submission, recovery and reading member logs. The web worker uses
frontend-design for Runs, PR checks, account credentials and owner
settings. Each worker owns tests inside their own directory.

Parent checks cover a populated distribution upgrade and restore, older
clients, real Git pushes, manual and automatic work on the same PR,
a failed latest run blocking a queued merge, revocation, interrupted
execution, private logs and two live clients. Exercise scheduling twice
per slot and across a skipped slot, check reusable version pinning and
observe disappearance and return of a ref. Use harmless local commands
with the actual runner to check resource ceilings, lack of network and
host state, deadline enforcement, cleanup and cancellation. Keep
operator execution off for the rest of the suite. Record separately
whether the installed host can enforce the required controls.

### Distribution checks on disposable source archives

Before merging the two remaining worktrees, tested committed sources
123f652 and ac2f99e alongside CLI 80a3ffa on a disposable installation.
The web build used the installed dependencies after checking that both
the manifest and lock matched. The live integration test passed with
--browser --load. It followed the nested tag despite a branch of the
same name, published from the browser, verified a lost upload receipt
on retry, decoded a PNG at 320px and compared downloaded bytes. The CLI
found the single stored attachment. The guest browser never requested
private attachments. The release remained readable after tag movement.

Offline backup, idempotent withdrawal, byte restoration and reapplying
withdrawal passed. The four chunked boundary checks each took under
0.4 seconds. Four simultaneous 16 MiB uploads and a comment finished
in 1.581 seconds. The CLI comment took 0.118 seconds. The server's
peak resident memory during the transfer phase was 219.1 MiB.
The loopback TLS proxy test passed, including package transfers.
Keep these results tied to the tested commits until worker integration.

### Distribution integration

Integrated the tested backend 123f652 and web ac2f99e with the earlier
CLI 80a3ffa at 716065c. Retain the worker checkouts until the completion
reports arrive and compare any additional commits before cleanup.

The first historical upgrade check assumed Django would roll back a
whole sequence of reverse migrations together. The empty distribution
schema reversed successfully before the landing guard refused to discard
a closed review. Test each guard at its own boundary. Check the refusal
reason as well as the entire schema, run the current server at the latest
migration, and verify replay of an actual published release afterwards.
The revised test passed on the four archived baselines without an
unapplied migration warning. Include live browser distribution acceptance
in the normal check script. Keep concurrent load opt-in.

### Distribution review decisions

Sol flagged leading zeros in the HTTP Content-Length header.

1. A third-party upload client can send a padded positive decimal length.
2. Rejecting the header blocks an otherwise valid file upload.
3. It is recoverable if the user controls the client's formatting.
4. The visible 400 gives no remedy for an HTTP formatting problem.
5. Normalizing the transport value costs two lines in one existing file.
6. This is uncommon, but repeated retries from that client always fail.
7. Waitress and the middleware already parse decimal transport lengths.
8. Restrict normalization to transport and keep strict metadata and byte checks.
9. An error message cannot change a third-party client's request.

Check with a real fixed-length request. If reproduced, accept the legal
transport representation while preserving the canonical metadata rule.

The added Waitress case sent one byte with Content-Length 0001 and
canonical metadata. It received 400 invalid_input before the fix and
the original 200 receipt after it, even with no remaining quota. All
19 focused transport and distribution tests passed. The backend Sol
review had no other material findings at 716065c.

Sol found that package publishing depended on a directory listing.
A Git fixture with a non-UTF-8 filename and a separate unreadable ref
reproduced both list failures. The new exact branch endpoint returned
the expected head despite a tag with the same name, and the upload
succeeded. Both clients still confirm the selected commit at publication.

The second client finding concerns the credential list on Account.

1. An owner pages through package tokens, goes to Newest and reloads.
2. Account switches to repository tokens. The user must find the correct list again.
3. The selection is recoverable. Both credential families have numeric IDs.
4. Different headings identify the active family but switching is silent.
5. One component can keep the selected family in the query with both cursors.
6. Reload, Back and Forward are ordinary account navigation.
7. Neither cursor identifies the selected family when both lists have been paged.
8. Keep one-time values and uncertain issuance state attached to their original family.
9. Extra instructions cannot restore the selection or browser history.

Fix selection in the URL and exercise a history round trip with both cursors.

Sol confirmed the branch and credential fixes and raised a regression
in the interaction with Pending forks.

1. A user switches token lists while a fork retry or cancellation is unresolved.
2. A successful retry can leave a stale pending row and cancellation can lose its retry ID.
3. A new request cannot reproduce the missing receipt without that ID.
4. The pending action disappears silently.
5. The fork endpoint already includes its cursor. Dropping two redundant arguments suffices.
6. Switching between the two token lists now changes the query on each switch.
7. Server receipts remain available only if the client retained the key.
8. Fork pagination still changes the endpoint and Refresh forks still starts a fresh request.
9. A warning cannot recover the dropped callback or the key.

Test a lost cancellation acknowledgement through a package token switch.

The regression test lost Retry cancellation after switching to package
tokens. With the fork endpoint as the sole identity of that list, the
retry sent the original UUID and confirmed the cancellation. All 37
affected browser cases passed on the rebuilt frontend. Type checking
and formatting passed. The token selection test waits for the package
form before selecting a repository shared by both forms.

### Distribution verification

At 84133e4 the integrated check passed 159 Django, 95 CLI, 21 frontend
unit and 114 Chromium cases plus the live workflows. Reused unchanged
checks after the two Sol reviews. Both reviewers verified the original
fixes. The client recheck also led to the fork regression test above.
The final distribution and transport selection passed 20 Django tests.
The browser published a release and recovered a lost attachment response.
Inspected separate desktop and 320-pixel captures with the changed
controls outlined. The production build still warns about dependency
directives and the main chunk exceeding 500 kB.

The four upload routes each accepted 16 MiB and refused one byte more.
Four concurrent maximum uploads and a comment finished in 1.684 seconds
on this installation. The comment took 0.129 seconds. Peak server RSS
was 218.8 MiB during acceptance. Verified checksum rejection, withdrawal
after restore, anonymous access changes, token isolation and revocation.
HTTPS through the loopback proxy and offline restores across the four
earlier releases passed. No external files or credentials were used.

### Automation upgrade baseline

The offline restore script now archives distribution at e0387cb. It
publishes a binary package with the old CLI, then uses both client
paths to replay its UUID, resolve the pinned source and download the
same bytes after migration and after restore. Isolate the populated
0008 downgrade guard before testing subsequent migrations. The full
five-baseline restore passed with 0008 current. Repeat with 0009 and
the new clients to verify an actual version transition.

### Automation review and launch probe

The distribution workers returned the tested heads 123f652 and ac2f99e.
Saved their UI captures and removed both clean, merged worktrees.

Astra and Sol identified four gaps in the first automation proposal.
Every branch rerun requires manual, even after a scan. Dispatch receipts
identify the server-derived kind and dedicated credential. Keep original
authority independent of the trigger. Never release logs until cleanup
and final checks succeed. Tests must cover a lost response followed by
a different credential, a blocked rerun and log reads during a second
step and after a failed final check.

A trusted local Python probe under a transient systemd user scope
exited 74 when its permit pipe closed before readiness or just after it.
Only the positive control produced job output, with launcher diagnostics
on a separate descriptor. A second probe confirmed a 32-character
InvocationID, active scope, expected cgroup and parent slice, kill on
out-of-memory, eight-second runtime and two-second stop timeout. This
only demonstrates the proposed handoff mechanism. Kill the real worker
before registration, after readiness, after recording permission and
during execution. Require no late job start after reconciliation, no
workspace reuse and no surviving scope. Exercise mismatched invocation
identity and verify the reconciler leaves the unrelated unit alone.

### Automation client agreement

Neon independently found that the same UUID could name manual and
external dispatches. Fingerprinting the token alone would still allow
an external caller to consume an owner's account key in another
repository. Use separate receipt namespaces per dispatch token and
test independent admissions across credentials, exact replay and
same-token conflicts. Retry with the original credential.

Only triggerless revisions are reusable. Test disabling a transitive
dependency, publishing its replacement and explicitly updating callers.
Check a stale validation and a 33rd name, raw and expanded limits, the
queue cap during cancellation, and refusal to cancel a recovery case.
Test Settings tab changes with edits in progress, a shared policy
version conflict, a runner-only blocker, a member becoming a visitor,
dispatch token history, and keyboard links to matching log lines.
Bind workflow publication retries to the exact file digest using the
package CLI pattern so a missing first submission cannot publish a
different command on retry.

### Compatibility with the distribution server

At 9130f18 a signed-in owner of a fresh repository received 404
not_found for the workflow list, run list, branch requirements, PR
runner checks and dispatch credentials on the distribution server.
Repository access, account tokens and the version-zero manual policy
remained readable. Keep these existing controls usable when an optional
automation read is unavailable. A single missing detail can also mean
a bad ID. Preserve the distinction from repository_not_found, 401 and
403, which require clearing the affected private data. Repeat with the
new clients against the archived server after integration.

### Stage 6a implementation and initial reproduction

The second round approved 9130f18. Astra went from 7 to 9, Neon from
7.5 to 9 and Sol (covering Opus under the quota fallback) from 8.5 to
9. The three Astra worktrees start at 54408ba which adds only the
older-server compatibility observation.

The new acceptance path creates a disposable repository, pushes main
and topic and opens a PR. On 54408ba that setup succeeded before the
installed CLI rejected workflow validate as an unknown operation.
The acceptance assertions after that point await implementation.
Run tests/acceptance.py --automation with execution disabled and repeat
with --runner on a capable host. Only the opt-in operator subprocess
receives the systemd connection and runner setting. Check three distinct
admissions using one UUID on two dispatch tokens and an account, blocked
revoked work, immutable dependency history, reader logs, merge eligibility,
schedule deduplication and source recreation. Verify separately that a
failed latest attempt also prevents landing.

### Proposed delivery and moderation boundary

The [integration proposal](../../docs/integrations.md) and
[examples](../../docs/fixtures/integrations.json) specify signed events
and declared issue and PR submissions. Review-agent access follows in
its own contract. The operator pins recipients outside repository data.
This requires deliberate configuration changes when an address rotates.
It avoids resolving a second address at send time. A private installation
can use the host without enabling any outbound sends. A separate delivery
process owns side effects and can be stopped during restore.

The existing CLI validates issue keys exactly. Preserve its shapes.
Use separate attribution reads so older clients continue to open issues.
Keep held proposals outside public tables until eligible. Test a withdrawn
sponsor, changed visibility, a moved head, owner decisions racing approval
and replay, no premature notifications, and no outgoing opening event
for declared automation. Compare the exact published author and number
in both clients.

OpenSSL reproduced the signature from the fixture body and public test
bytes. The example's next attempt follows the failed attempt by 30 seconds.
Before approval, review failure behavior during queue growth, configuration
changes and interrupted delivery. During implementation use a disposable
local TLS receiver with an injected test transport. Verify signed bytes,
duplicate UUID handling, response loss, disabled sending, stop on revocation,
re-enrollment after restore, no redirect and safe failure without trust.
No provider or external receiver participates in these tests.

### Automation integration in progress

Merged the CLI at 7bc0fcd. The original and landing acceptance suites
passed without the browser against the previous server. The automation
scenario reached workflow validation and received the expected 404 from
that server. Added opt-in checks for timeout, output overflow, exit code
and cancellation in a second step while the first step's log is withheld.
Ruff passed. Execution of these new assertions needs the Stage 6a backend.

Sol flagged two new recovery messages. A structured 503 recovery_required
refuses a write, so telling an owner to retry is wrong. Preserve uncertainty
for missing, malformed and transient responses. Also accept the command
quoting finding for automation. The earlier policy commands are outside
this change. The low-impact assessment follows.

1. A maintainer can copy a branch name with a zero-width space into a filter.
2. The next-page command then rejects the backslash in the displayed escape.
3. The failure is reversible if the maintainer still has the original name.
4. The failure is visible, but the branch character is invisible.
5. It takes one short quoting helper and four changed call sites in two CLI files.
6. Such refs are rare but other contributors can choose them.
7. Git accepts the original ref. The CLI rejects the changed one.
8. Preserve existing quoting for printable inputs and test the original bytes.
9. Bash byte escapes make the copyable command unambiguous without a new flag.

Both CLI regressions failed before the fix. Both then passed, including
malformed and transient 503 controls. Bash reproduced the original UTF-8
bytes with both a zero-width space and an apostrophe. All 115 CLI tests
passed. The two focused tests passed again after changing one test literal.
Ruff 0.17.7 with its broad defaults also reported existing CLI style
findings. The changed files passed the repository's configured rules and
formatter. No broad rewrites were made.

The fresh Sol recheck approved efb71f6 with no unresolved findings.
The five-release restore suite passed before integrating 0009. On the
archived distribution server the new CLI identified all five unavailable
automation reads and still displayed the manual policy and account
credentials. The new opt-in queue test changes a required workflow after
a passing run. It checks the unchanged remote tip after a failed check
and compares the verified merge result with the remote after a fresh
success. That sequence awaits execution on the integrated runner.

### Planning the discovery follow-up

The Astra architecture pass at f4cc753 proposes separate discovery
queries. Keep existing Repo, profile, repository list and star list
contracts so older clients keep working. The open design questions
below go to the discovery council after the integration and developer
tooling contracts settle.

- A maintainer switching repositories wants to see real changes. Save a
  small last-change record per repository. Use the server's observation
  time for pushes. Commit dates, file timestamps and visits cannot tell
  us when a push arrived. Compare branches and tags under the writer
  lock, including mixed push results. Record a pending observation before
  receive-pack so interrupted updates can be reconciled without changing
  Git's reply. Reuse verified merge results and transactional discussion
  events. Backfill only known history. Test a forced update, tag deletion,
  interrupted receive, rejected push, equal timestamps, revocation and
  a sixteenth eligible repository. Decide whether the switcher should
  include every public repository or only memberships and stars.
- Query the full authorized collection before ranking and paging. Share
  filters across Repositories and Stars. Combine literal names, owner,
  visible fork status, visibility, role, language, recency and stars.
  Preserve the complete query for the next page in both clients. A
  bounded filename scan can supply language counts without reading source
  on list requests. Bind the index to a branch tip and visibility version,
  invalidate it when either changes and disclose gaps in coverage.
- Let an account order public projects it owns or has starred, including
  other people's forks. Twelve slots is a proposal. An edit replaces the
  order atomically with version checking and a retry receipt. Unpublishing
  and unstarring another owner's repository remove the affected pin.
  Check that republishing cannot restore it silently. Resolve whether
  choosing public pins also makes an otherwise hidden profile visible.
- Rank personal suggestions using the languages of owned public projects.
  Exclude existing stars and the user's own repositories. Explain the
  overlap and provide a useful route to Explore for new accounts. Keep
  private work out of recommendations by default. Test disjoint project
  sets, an empty index and visibility changes.
- Select the root README and file list from the same captured commit.
  Recheck access and visibility before returning them. Keep file navigation
  available for absent, binary, oversized or unsupported README files.
  Treat repository text as untrusted. Avoid external requests on open.
  Test a branch movement during loading and a direct link to a subfolder.

The Astra frontend pass at d6fea6e favors keeping Repositories first on
Home. Give it a visible search field, New repository and links to Stars,
Feed and the user's profile. Reuse the search form on Stars. Show active
filters even when the controls are collapsed. Use Previous and Next for
alphabetical results. Keep query parameters through login and history.
A separate Feed can explain each suggestion and remain optional without
displacing search, Activity or Inbox.

The two planning passes disagreed on profiles with only external pins.
Propose that the first public pin makes the profile visible. Explain the
effect on the profile and biography before saving. Count owned repositories
separately. Hide the profile again if the last qualifying pin disappears
and no other eligibility remains. The editor should show the selected
count, links, keyboard reorder and removal, and searchable Yours and
Starred choices with an explanation for readable private items. Leave
removal available at the cap. Test the seventh, twelfth and thirteenth
choices, including concurrent edits and a lost acknowledgement.

Use a dedicated switcher disclosure that fetches on open. Show the reason
and time, mark the current project in place and return focus on Escape.
Keep the expanded README below the branch tip, before the files, with a
keyboard shortcut link to the tree. Preserve direct paths and pinned tag
browsing. Check keyboard navigation, 320px, 200% zoom and history.

### Stage 6a live acceptance and independent review

Integrated backend d1651b4 and frontend 9723952 at 0280b10. The CLI made
a real PR dispatch, read private logs as a reader and received distinct
runs for the same UUID under two dispatch tokens. Real isolated jobs
passed containment, cancellation and mid-run access loss checks. A newer
cancelled run and a failed replacement each stopped a queued merge.
A fresh success resulted in the exact verified remote tip. Chromium
published a workflow, lost the response to dispatch and recovered the
same ID before cancelling it. CLI readback saw only one run. The five
restore baselines passed, including 0009 reversal refusal and replay of
a cancelled waiting job. Context7 was still quota limited. Checked the
cookie interface against the installed Playwright declarations and
the live browser.

Accepted the API review findings. Under full queue pressure an early
source could repeatedly displace the scan cursor. Preserve the next
position and revisit missed pins after wrapping. Match run filters to
the existing 4,096-byte PR head limit. Protect the unreleased 0009
schema against incomplete definitions and successful runs with skipped
steps or pending launch state. All three new tests reproduced failures
before the fixes. The focused 36 Django tests passed with execution on.

Accepted the execution review's five findings. The isolated Astra repair
covers crash recovery during directory creation, failed exec reporting,
truncation despite cancellation, never-started steps and the cleanup
deadline. Preserve refusal to delete an unverified workspace. Recheck
the integrated changes with the new success guard.

### Stage 6a rechecks

The API recheck confirmed scan progress and ref filtering. It found
three invalid database writes that still succeeded. New tests reproduced
a NUL in a branch, a missing command in the expansion and a launch
cleared by the same statement that reported success. Migration 0009
now checks all three. Mixed commands around nested pinned reuse retain
their order. All 22 workflow tests passed.

The web fixes preserve query and cursor after admission, retry member
reads after a refused write, fetch logs for the final result and reveal
a line hidden by a filter on history navigation. The recheck found that
native fragment changes share a router key. The new Chromium assertion
failed before using both key and fragment and passed afterward, along
with all 16 Runs scenarios.

Defer the existing numeric ID limit in the shared web client.

1. A generated ID exceeding the exact JavaScript integer range would
   require more than nine quadrillion sequential allocations.
2. The browser would refuse to display that record.
3. The record would remain available in storage and the CLI.
4. The response validation error would be visible.
5. A change would affect dozens of validators, route builders and API
   representations across all features.
6. This exceeds the supported size of the installation.
7. The existing validator rejects unsafe values.
8. A partial conversion could open the wrong record.
9. Retain the visible rejection until a coordinated ID format change.

Merged the isolated runner repair at 4198651. The second Sol pass
identified cancellation during registration, a possible late commit,
a child retaining stdout and a relay translating SIGPIPE into exit 243.
Each new regression failed before the fix. Preserve signed wait results
in the relay, stop waiting for descendants, leave a commit reserve and
bound writer-lock contention. The worker cannot bound a kernel stall
after SQLite starts a write. All 52 targeted Django tests passed with
execution enabled. The live browser and CLI exercised real isolated
commands on the PR head, including cancellation, failed and successful
replacement checks. The five offline restore baselines and HTTPS passed.
Inspected desktop workflow validation and the 320px searchable log.


### Workflow verification baseline

At 5b8497e typechecking, the production build, 25 web unit tests, 131
headless Chromium scenarios and migration checks passed. The default
Django run discovered 208 tests and skipped the 25 operator-only tests.
The separate 52-test run enabled all 25. The standalone 115 CLI tests
and upgrade passed in the first split batch. All four live browser
workflows passed in the second. The release retains dependency directive
and bundle size warnings. Review was by Sol in two rounds. The design
council used Sol for the rate-limited Opus slot.

Added 5b8497e to the offline restore script. All six releases opened
their respective backups. The workflow release cancelled the waiting
job without enabling execution, then returned the original workflow and
job receipts without requeueing.

### Stage 6b integration decisions

Use 5b8497e for the workflow restore check only. Branch workers from
the approved integration contract at 8f80ee3 or later. Migration 0009
includes the ordered expansion and launch checks. Keep it unchanged.
Use [the delivery and moderation contract](../../docs/integrations.md)
and its [examples](../../docs/fixtures/integrations.json). Preserve
the original Issue, Pull and Repo responses.

Astra and Opus identified an ambiguity about authorization after a
browser logout. Subscriptions are repository settings approved by an
active owner. Browser contributions remain pending across logout but
lose publication authority on password change or recovery. Token
submissions depend on that exact token. Rights must still permit
the operation. Keep owner rejection available when approval fails.

Capture the audience version in each preview. Admission records for
runs and merges let us exclude completions across private intervals,
including reconciliation and earlier attempts without a version.
The event records the admitted revision even if execution never began.
New automatic submissions have their own receipts and attribution.
Ordinary PR request IDs stay independent.

Cap the queue, count missed events and expire unsent work after a day.
A target configuration outage pauses waiting work. A confirmed change
stops delivery to the old configuration. Reconcile admitted attempts
after a crash without discarding uncertainty. A restored database cannot
detect restore on its own. Keep timers stopped until the operator has
disarmed every repository.

- The backend worker owns backend/, including migration 0010, settings,
  transactional event capture, authority, moderation, disarm and delivery
  commands. Test the actual command with a disposable loopback TLS server,
  injected address transport and test CA restricted to test code. Exercise
  timeouts, no redirects, queue limits, stop during sending, interruption,
  recovery, duplicate IDs, invalid configuration and rejected downgrades.
- The CLI worker owns cli/, its tests and user guide. Exercise stdin and
  terminal safety, opaque identifiers, paging, replay and older servers.
- The frontend worker owns frontend/ and browser fixtures there. Apply
  frontend-design, keep the current shell and check keyboard and 320px
  flows, drafts, access transitions and interruption during submission.
- Parent owns shared examples, documentation, scripts and tests/ at the
  repository root. Verify signed bytes independently, old client behavior,
  real cross-client moderation, restore, credential loss, public attribution
  and live browser workflows. Add the integration check to the default
  script after assembly. Use no real external receiver or provider.
  Independent Sol reviewers check the integrated changes.

The shared fixture check passed. Running the new optional live test at
70876ad stopped at the missing contribution CLI command after creating
a disposable repository. Use it again once both clients and API exist.

Neon identified a policy refusal that the shared 403 handler could
treat as access loss. Preserve the draft and refresh the policy. Add
both contribution links to sign-in returns. The contract now defines
null fields, uncertainty, attempt ordering, retry errors, sponsor scope,
older servers, subscription input, delivery focus on phones and the
60-second delivery batch. Initial and terminal examples cover the
client states. A missing configuration fails a new subscription with
409 destination_changed. A worker pauses queued deliveries until it
can read a valid file. Client confirmation never implies transmission.

### Developer tooling planning notes

Two read-only Astra passes at e9c91ed reviewed architecture and browser
handoffs for Stage 7. Both favor extending the existing clients. The CLI
selects an identity. The browser uses its own session. The server exposes
the authenticated ordinary token's account and scope without returning
credentials. Avoid a new service or schema migration if the existing
permission and routing boundaries suffice.

Keep a selector and trusted origin per canonical worktree in user-owned
configuration. An explicit account overrides the binding. A missing
named credential must never select the default. Ignore checked-in
configuration and commit author details. Report resolved identity,
source of credentials, repository, effective rights, helper availability
and API and Git transport results separately. A successful anonymous
read cannot verify authentication. Never test access by pushing.

Use current IDs or resolve owner/name and aliases. Verify the complete
origin, including port, before passing any credential to Git. Isolate
configuration, prompts, URL rewrites, hooks, helpers and redirects.
Clone into a new directory and handle an absent main or an empty remote.
Check out a PR into a new directory at its verified detached head.
Recheck the tip and refuse movement. Push only the current branch and
the captured commit without force. Preserve the acknowledged result
when follow-up verification fails.

Print credential-free browse links by default. Preserve review tab,
thread, path and line context, ref and expected OID through login.
After a successful topic push, offer the existing new PR form with its
source selected. Give the reviewer a copyable checkout command when the
CLI can run outside the server checkout. Retain plain Git alternatives.
Test wrong-account denial and reserved or Unicode path characters.

Plan a versioned machine-readable operation catalog, bounded serial
pagination and field selection. Preserve older response envelopes,
status, retry hints, UUIDs and JSON stdout. No implicit write retries.
Check Chromium, Firefox and WebKit availability before finalizing the
compatibility matrix. Cover touch, keyboard, zoom, reduced motion,
clipboard denial, history, network delays, expired access, stale tips
and preservation of reading position. Measure requests on a real PR.

### Stage 6b council decision

All three reviewers cleared the revised contract at 8f80ee3. Astra
scored it 9.5 after 6.5, Neon 9.5 after 6.5 and Opus 8 after 7.
The parent fixture check and Ruff passed after adding the subscribed
control. The live exercise still needs the worker implementations.

Opus's launch condition distinguishes the restore baseline from the
worker base. Use the approved contract at 8f80ee3 or a descendant that
includes the runner repair, all examples and contract clarifications.

Consider the smaller Opus findings together for the contract and the
parent's existing moderation test.

1. Owners really rotate receivers, restore backups and inspect uncertain
   attempts. Anyone with a token can enter an excessive audience version.
2. An unclear receiver exception or untested event can expose private IDs.
   An ambiguous timestamp or input error costs diagnosis time.
3. A disclosed event is irreversible. Other errors permit corrections.
4. A broken suppression test could pass silently.
5. Specify recovery timestamps, deployed destination rules and integer
   bounds in the current documents, plus one subscribed test and control.
   This adds no production code or dependency.
6. Every publication passes through the suppression decision.
7. Existing empty-history checks alone cannot prove it.
8. Exercise subscription with delivery disabled. Do not add a deployment
   override or change the HTTP error envelope.
9. Keep the error detail examples, branch only on codes, and require the
   backend worker to test a subscribed publication with actual local TLS.

### Review agent proposal for F5

A reviewer who wants advice on two commits currently has to assemble
a patch by hand. The [proposal](../../docs/review-agents.md) lets that
reviewer inspect the exact input before sending it to a provider or
bringing it to an existing signed-in tool. The host only sees advice
the reviewer chooses to share. No advice can approve or merge a change.

I inspected help for codex-cli 0.177.4, Claude Code 2.1.346 and agy
1.5.30. They expose different controls for user settings, tools and
session storage. Read-only file access alone would still give a model
unrelated context. Claude Code bare mode would also lose subscription
login. The proposed subscription workflow gives the user a verified
prompt for their own Codex, Antigravity or Claude Code session. It never
starts a provider process from repository content or borrows a session
token. API routes each have a fixed endpoint and a separate explicit
confirmation. No provider received a prompt during design.

Keep migration 0010 intact. The backend worker owns policy, preview,
historical advice, immutable receipts, authorization and migration 0011.
The CLI worker owns the six commands, provider requests, bounded failure
handling, three subscription handoffs, sharing, tests and examples.
The web worker owns settings and review UX, copy fallback and browser
tests. The parent owns fixtures, combined tests, upgrade and restore,
operator docs and independent review. Check exact synthetic bytes and
human-only authority even when advice claims an approval. Exercise
every route without real credentials, external sends or provider costs.

### Developer tooling feasibility

Git 2.56.1 pushed a captured object ID from an empty temporary bare
repository that borrowed objects from a checkout with a space and colon
in its name. Git accepted a new branch and a fast-forward, then refused
to move it backwards. The sender retained no refs. A rejecting pre-push
hook and URL rewrite configured in the source did not affect the transfer.
The receiver passed strict fsck. This local experiment checks
[alternate path quoting](https://git-scm.com/docs/git#Documentation/git.txt-GITALTERNATEOBJECTDIRECTORIES)
and [object-ID refspecs](https://git-scm.com/docs/git-push). Verify real
authenticated HTTP separately, including denial, malformed replies,
missing objects, aliases and a concurrent branch change.

Use a fresh Git invocation with a minimal environment for local inspection,
then a separate one for transport. Never expose a credential to a Git
operation reading the source checkout's configuration. Never let a
repository select a credential origin. Preserve the caller's checkout,
branch tip and configured remotes on success or failure.

The Git transport check against the current loopback server used an
isolated temporary sender, a process-local authorization header and two
disposable users. A reader could not push. The owner pushed through the
canonical URL. A reader fetched the advertised tip through the old URL
after a rename and cloned through the new one. The saved clone configuration
contained no credential. Revocation denied a later read through the old
name. The sequence took 0.462 seconds after setup. This checks a possible
transport for the [tooling proposal](../../docs/tooling.md). CLI account
selection and error handling still need implementation and acceptance.

### Stage 6b CLI integration

Merged 58695af at c5f2206 after checking the new CLI against the previous
live service. Both hook list and contribution policy reported not_found.
Ordinary issue creation and listing still worked. Removed the clean
merged worker checkout and its branch. The worker reported 128 tests,
then 17 affected tests after a final change. Combined verification is
still pending for the new APIs.

### Stage 6b web integration and client review

Merged 669b1d0 at 1ff7a8d and removed the clean merged checkout and
branch. The integrated production build and headless workflow check
passed on the previous server. All 129 integrated CLI tests passed.
Committed a separate live browser moderation check at 441b4d1.

Sol identified two edge cases in newly introduced client flows.
Assess the small changes before applying them.

1. An owner leaves an uncertain delivery open overnight. A contributor
   chooses a long nested branch that already works for manual review.
2. The owner sees an unusable action and the contributor cannot submit.
3. Neither failure permanently changes server data.
4. Both errors are visible but the cause of a rejected branch is unclear.
5. A deadline check and timer fit the existing details view. Exact
   branch resolution can use the ordinary 4096-byte limit while package
   and tag validation keep 1024 bytes. No new dependencies.
6. Both cases are uncommon. Old tabs are plausible after an outage.
7. Server-side expiry prevents late sends. Only the new declared browser
   path requires the restrictive lookup to open an otherwise valid PR.
8. Keep uncertain retry receipts available after expiry. Verify package
   limits independently and retain the original Git lock.
9. Disable the expired action and check time again on click. An error
   message alone cannot make a valid branch usable. Cover both with tests.

### Stage 6b delivery and moderation review

1. An owner can retry a moderation decision from a script with a changed
   value. Another writer can hold SQLite while a receiver replies.
2. A misleading input error hides UUID reuse. A lost result can cause
   an extra transmission and leaves uncertainty in the history.
3. Repeating an external action may be irreversible.
4. The error is visible, but the operator cannot recover the original
   HTTP response by inspecting the queue.
5. Move one validation and bound the wait for the existing final write
   by the remaining batch time. Use the existing SQLite connection.
6. Contention is plausible with uploads, even if bad retries are rare.
7. Receivers should deduplicate, but this cannot repair local history.
8. Keep current authorization before replay and network I/O outside SQL.
9. Test a changed decision and real contention after a simulated 2xx.
   Never retry the transmission to save a known result.

### Stage 6b verification

Merged 2107148 at d94f01c. Removed the clean merged backend checkout and
branch. All 241 Django tests passed with real sandbox execution enabled
on the development host. Migration drift checks and Ruff passed. The worker used
disposable local TLS for signed delivery. No external receiver was used.

Reproduced an incorrect 400 on a changed moderation decision, an
inconsistent parent after a fourth attempt with UPDATE OR IGNORE, and
a lost 204 when another SQLite writer held the lock for 600 ms.
88bf4d0 and 898dd15 fix all three. A separate same-number overwrite
test confirmed the authorship guard in 0006 already protects attribution.
Both Sol rechecks cleared their findings. The client fixes in 3ba05ed
passed eight source tests, three unit tests and 16 Chromium scenarios.

Live headless acceptance passed for moderation, automation with real
isolated jobs, verified merges, distribution and the original hosting,
collaboration, identity and discovery workflows. Inspected the desktop
confirmation and phone delivery history. The restore check exercised
all six previous releases, verified refusal to drop integration history
and disarmed the restored subscriptions twice without changing the
source queue. A receiver must still handle duplicate deliveries when
a crash or prolonged storage outage prevents recording the outcome.

### Review-agent confirmation and recovery

Astra's first review identified two places where a retry could refer
to a different review. Hold the repository writer lock through preview
and compare both authorized snapshots. Require the original origin and
actor when sharing. Check the configured origin locally before opening
the body file. The server checks the declared username against the
current principal before receipt lookup. Keep policy and tip checks
after exact replay. Test another account, a different host and a
close and reopen without new commits.

The combined check will run the CLI on disposable data. Only its test
process redirects the three fixed service names to loopback and denies
other network destinations. A temporary certificate covers the three
hostnames. A synthetic sender passed the three TLS harness checks,
including exact JSON bytes, local authentication headers and response
envelopes. Test the actual adapters after implementation. No external
API or subscription was used. The restore script now covers 5734086
as its seventh archived backend. Its held issue, original receipt and
queued event passed upgrade and offline disarm before adding 0011.

### Review-agent recovery and billing

Opus raised lost paid answers, partial output and ambiguous billing.
A direct run now reserves a new local file before contacting the service.
Save the complete answer before writing stdout. Keep the reservation on
failure so repeating a command cannot silently buy another invocation.
The 16,000-character limit applies at share time. Use a 300-second
deadline and 8192 output tokens for each API. This doubles the proposed
token ceiling while bounding exposure. Explain the budget before sending.
The provider still controls completion, prices and account eligibility.

The [request contract](../../docs/review-agents.md) links to the service
references checked for reasoning budgets, finish reasons, Google data
terms and Claude Code credential selection. Keep the region-specific
conditions in the Google disclosure. Require protocol 1 on all previews
and bind it to the confirmation. The fixture now specifies URLs, headers,
warnings, tool recipes and failure cases. The local TLS probe passed for
each route with exact headers, answer bytes, output permissions and
stderr checks using a synthetic sender. The eventual CLI must repeat it.

### Developer tooling catalog examples

The proposed [catalog](../../docs/tooling.md#catalog-format-and-script-compatibility)
distinguishes route discovery from permission to invoke an operation.
A general client may project repository, issue and pull lists. Compare
its advertised fields to the existing client fixtures before branching
workers. The local check in tests/tooling.py passed on all three lists.
The future backend must test full route coverage, including alternatives
and optional content suffixes. Keep confirmation-sensitive actions in
their dedicated commands. Account selection, local binding removal,
diagnostics and Git return values have examples in the same proposal.
This is design input for the later council. No tooling route is live yet.

### Review-agent client compatibility

At e495ecc Astra scored 8, Opus 6 and Neon 7. All requested changes
before fan-out. In addition to the revisions above, use 409 policy_changed
for a removed route before testing a policy no-op. Distinguish disabled
advice from lost membership. Keep older Integrations and Review controls
available. The command prefix removes the conflicting origin variable,
restores the default loopback port and refuses unsupported origins.
Only an open matching comparison can have current advice. Provider
responses now exercise decimal metadata and ignored reasoning sections.
Bound stdin independently of the regular file path.

The backend worker should test stale policy and permission changes during
preview, SQL replacement, a no-op receipt on downgrade, long and binary
files, moved tips and same-tip lifecycle changes. The CLI worker should
exercise every failure example, validate complete private output before
printing success and reject accidental repeats. The web worker should
test access transitions, pending edits, old servers, qualified historical
labels and copied commands at each supported origin. Parent acceptance
uses the seven restore baselines, three local TLS services, three exact
handoffs, ordinary human review checks and browser-to-CLI comparisons.

### Personal discovery design draft

The [initial proposal](../../docs/personal-discovery.md) collects the
two planning passes for F1–F4 and F6–F7. It proposes 12 public pins,
explicit disclosure before a pin makes a biography discoverable and
a recent switcher drawn from memberships and stars. Keep repository
activity separate from personalized suggestions. The switcher limit
of 15 and the README position come directly from Firstpick. These
choices precede the discovery council. Settle the wire examples,
observation recovery, upgrade and scan budgets before implementation.

### Provider failure cases

Opus's recheck at fad170b requested explicit billing text plus tests of
rate limiting, server failure, malformed results and single dispatch.
Include the related proxy and file-mode checks in the local TLS exercise.

1. Developers may work behind a proxy, save to a shared checkout or
   keep an API key in a shell used to launch a subscribed tool.
2. A surprise charge or disclosure can be permanent.
3. Retain the reserved path even when no usable answer arrives.
4. A user may notice a bill or wrong route only after sending.
5. Extend the existing contract, examples and local transport tests.
   No additional production endpoint or dependency is needed.
6. Provider failures and reused shells are ordinary operating conditions.
7. Excluding proxies and checking parent ownership need independent tests.
8. Use operating system TLS verification and local-only test resolution.
9. Verify 429, 500 and invalid JSON with one request and no saved answer.

The synthetic sender passed the three successful responses and ten
failure cases through disposable TLS receivers. The receivers checked
that the private file existed before responding. The test also checked
request counts, disclosure text, saved bytes and diagnostic suppression.
This verifies the test setup. Repeat with the real CLI after integration.

### Stage 6c council decision

At fad170b Astra approved at 9/10 and Neon approved at 9/10. Opus
scored 8/10 and agreed once the billing and failure cases were explicit.
Commit 555bd7c meets both conditions. The CLI must match the fixture
warnings verbatim and reject a changed digest or origin locally.
Against the previous CLI, the live test reached the first policy
read and failed because the advice command did not exist.

Start the three isolated implementations from the commit recording
this decision. The backend downgrade guard should explain that
"Removing advice would discard" saved data, including a receipt-only
no-op. The parent will check the restored copy with every route disabled,
the copied web command against the live CLI, and the absence of any
provider traffic outside disposable local tests.

### Stage 7 client boundaries for the next council

A named selector validates the expected username before a repository
request. An old host must still work with existing unbound commands.
Doctor distinguishes the selected gp credential from credentials
managed separately by Git. A browser link carries a numeric repository
ID and, for a file, the observed revision. Recheck links after a push
and through sign-in. Keep copied CLI commands independent of browser
credentials. See the [proposal](../../docs/tooling.md#resolving-the-account-before-a-request).

I checked the 14 proposed general write paths against the current Django
resolver with numeric example IDs. Each reached its intended handler.
The standalone fixture check passed for doctor, account selection,
projection and links. The backend must separately verify method, body,
permission and retry metadata across all routes. Both clients must
retain the normal confirmation flows for sensitive operations.

For live acceptance, mix two accounts in one disposable checkout, then
rename the remote and push using the old URL. Verify the actual owner,
topic tip, untouched local refs and canonical PR link. Test the same
checkout with a reader, a revoked credential and a changed origin.
Check a fresh clone, detached checkout and private file link with
Unicode and a space. Request a projection that omits its paging key
and compare complete results against ordinary lists. Reuse a request
ID on a general issue write and assert one issue. Keep this separate
from the review agent integration tests.

### Stage 7 rehearsal and discovery scan limits

The new --tooling acceptance case reached the first schema read and
failed as expected on the previous CLI, which lacks that command.
The test is opt-in during implementation. A separate live probe against
the current host used a synthetic user with a process-local Basic header.
I checked the service packet, flush and content type on three upload-pack
advertisements and then cloned the corresponding repositories. Git
2.56.1 left main unborn both on an empty repository and with only topic
present. The second clone retained origin/topic. Once main existed,
the third clone checked it out. Every origin URL remained credential-free.

For the follow-up discovery design I constructed trees with 1,000
regular Python files in a subtree repeated at 10, 50 and 100 distinct
paths. I used the existing supervised Git adapter with a two-second
deadline, a 4 MiB limit and NUL-delimited recursive ls-tree output.
The 10,000 and 50,000 Python paths yielded 760,187 and 3,800,187 bytes
including the root entries. The counts excluded a symlink named link.js.
The larger successful scan took 13 ms on this machine. The 100,000
path case hit the byte limit. Repeated trees keep this synthetic test
cheap and do not measure a cold checkout with 50,000 distinct blobs.
The ordinary root listing and README read succeeded in all three cases.

Use separate file count and byte limits. An incomplete scan invalidates
the language estimate for that revision. It should never turn a partial
count into a Feed recommendation or hide a repository on an unfiltered
list. Only disclose incomplete coverage for repositories the viewer can
still read.

### Stage 6c backend integration

Merged 2f6fffa at 99a7998 and removed its clean worker checkout and
branch. The worker reported 258 Django tests including the separate
sandbox cases. The integrated populated upgrade passed. It exercised
the receipt-only and populated reversal guards, reopening an older PR,
sharing against both commits and restoring with all review routes off.
The seven-version restore run still needs the new CLI. Use the archived
5734086 service for client compatibility since the backend landed first.

A disposable live service accepted a member's read token for policy and
advice. After removing the member and publishing the repository, the
scoped credential received 404 and the account received 403. My first
probe expected the same 403 without credentials. The existing member
gate requires authentication first, so a guest gets 401. The corrected
probe passed on both routes and public Code remained readable. Keep
these cases in the combined test. A READ token always has a repository
under the 0005 valid_token_scope constraint and never inherits visitor
access when its grant disappears.

### Review advice during a long push

1. A reviewer retries a lost share acknowledgment while a teammate pushes.
2. An unrelated writer can delay recovery and return another 503.
3. A later retry can recover the saved ID. No duplicate is committed.
4. The error is visible but leaves the first outcome unclear.
5. Four production lines in advice.py can reuse authorization and replay.
6. The overlap is occasional, especially on active branches with big pushes.
7. Current coverage forbids Git reads but allows waiting for a writer lock.
8. Keep authorization and actor checks in the same transaction as replay.
9. A warning still leaves the outcome uncertain. Test the saved ID under
   a held lock and preserve locking for every new share.

Sol found no blocker at 99a7998. The optional recovery case failed
before the change with 503 in place of the saved ID. After adding an
authorized SQL lookup before locking, all 35 advice, transport and
migration tests passed. A new UUID still waited for the lock. A changed
actor and a revoked grant were refused. Ruff lint and formatting passed.

### Stage 6c client integration and verification

Merged CLI c3dd62e and web 528ffac at b30c3bf and fa61bbc. Removed
the two clean worker checkouts and their merged branches. The workers
reported 146 CLI tests, 31 web unit tests and 162 Chromium checks.
The combined production build and typecheck passed. Vite still warns
about dependency directives and chunk size. All seven prior releases
passed the restore checks, including recovery with review routes disabled.

Sol found two client defects. I reproduced both in focused tests.
The preview now pins the Git host on the run and share commands. The
browser accepts the same whitespace as Python, so a share containing
a UTF-8 byte order mark and a newline leaves adjacent entries readable.
The integrated 147 CLI tests, 31 web unit tests, 15 focused Chromium
checks, typecheck, production build, formatting and lint checks passed.
The live test saved both entries, opened the command on a 320px screen
and showed both as historical after reopening on the same tips.
I inspected the mobile and desktop captures.

Sol confirmed both fixes and identified a new risk in the printed
commands. The relative script name could select a different program
after changing directories. I reproduced the path mismatch, pinned
the preview interpreter and script by absolute path and reran all 12
advice tests in test_advice.py. Both printed commands ran from a directory
containing a decoy script with conflicting host variables. Only the
original service received the two reads and one write.

The live checks exercised three disposable HTTPS provider stand-ins
and three local prompt exports. They covered exact payloads, failures,
output reservation, receipt replay and a changed author. Advice left
the review decision and branch unchanged. The default check now runs
this scenario. No live provider, billable request or signed-in app
was involved. A subscription handoff requires the reviewer to verify
sign-in, submit the prompt and inspect the answer before sharing it.

### Stage 7 implementation split and acceptance

Use the [tooling contract](../../docs/tooling.md), its
[fixtures](../../docs/fixtures/tooling.json) and tests/tooling.py together.
Freeze the reviewed contract on top of 9bda8d0 before branching.

- The backend worker owns backend/ including the identity read, catalog,
  three projections and service tests. Check both directions of catalog
  coverage, including route alternatives, method restrictions, member
  authority and allowed fields. Keep existing list shapes for old clients.
- The CLI worker owns cli/ including documentation, profile selection,
  portable links, verified Git operations, doctor and script commands.
  Exercise real Git with disposable credentials, old unbound commands
  against a host without identity or schema, and credential isolation
  on failures. Preserve the origin and trusted client in advice commands.
- The frontend worker owns frontend/ including fixture and headless
  browser tests. Cover file and PR links, missing branches, keyboard
  copy fallback, a signed-out return and changed tips on mobile.
- The parent owns the shared docs, scripts and root tests. Exercise
  the cross-client cases above against the production build and live
  loopback service, plus HTTPS Git, old-host compatibility, registration
  coverage and a lost acknowledgment. Sol reviews the integrated
  credential and Git paths separately from the catalog and web paths.

### Stage 7 account and browser checks

Astra found two conflicts at a3b507d. A named, authenticated request to
/schema first verifies its identity, then uses its single catalog GET
as the result. The schema command and anonymous schema reads stay
credential-free. A review preview that resolves a named account must
print the selector in both follow-ups, including when it came from a
binding. Test from a different checkout with a competing default token.

The parent test now checks raw tokens and encoded Basic credentials
on both output streams, in account storage and in the resulting Git
remotes. It checks exit status, the push disclosure and token revocation
separately from grant removal. Exercise exact loopback ports including
implicit port 80, TLS, linked worktrees, symlink replacement, hostile
Git configuration, interrupted clone publication and remote verification.

The browser rehearsal used a private repository with a space and a
Greek letter in the filename. Sign-in preserved the original branch,
line and path on a 320px screen. The new PR form selected fix/http
and main. After a real push changed line two, the previous browser
showed the updated file silently for an old link without a line.
The new --tooling --browser check requires a moved-branch warning on
both links and no stale line highlight. Run it with the integrated CLI.

### Stage 7 catalog coverage and evolution

Opus identified two decisions at a3b507d. The shared fixture now lists
the nine GET exclusions alongside the 14 allowed writes. A member can
read existing advice through the general client. Preview and share stay
with the dedicated review commands. Preserve new optional catalog keys
in schema output and disable individual operations with unfamiliar
descriptors. A change of meaning requires a new version.

I expanded 98 registered API patterns on the pre-tooling host, including
optional suffixes, alternatives and both attachment roots. I resolved
all 119 concrete paths back to their handlers, then checked declared
methods with the session action rules. There were 80 GET and 62 POST
operations. Identity and schema should add two GETs. Check the exact
routes and their authority, since matching totals alone can hide a
missing handler. All nine excluded reads and 14 allowed writes resolved
with the right method. The fixture checks passed and rejected five
mutated operations with incorrect access, response, replay, paging
order or client availability.

The backend worker should test legacy list ordering and body projection
with different local numbers and table IDs. The CLI worker should use
a disposable service for Retry-After, a future descriptor and a known
route in one catalog, oversized responses and manual paging after
the hundred-page cap. No real credential or provider is necessary.

### Stage 7 browser and scripting review

Neon confirmed the account selector and GET exclusions identified by
Astra and Opus. The expanded example also exposed a real checker error.
All four binary uploads put their replay ID in X-Upload-Metadata and
the initial assertion required it in the body. The new fixture failed
that assertion before the correction. Code search pages rank original
repositories before forks, so give them a distinct ranked order and
keep automatic aggregation for strictly descending lists.

The remaining questions affect the proposed client contract.

1. A developer adds a second account, pages through policy data, creates
   a PR via the API or follows a verified push with a new PR link.
2. Overly strict home permissions block setup. Incorrect replay labels
   or branch results make recovery ambiguous. A different port risks
   sending credentials to the wrong service.
3. Credential exposure is irreversible. Incorrect status can be checked
   manually at the cost of repeating work.
4. A wrong port can be silent. An unavailable optional link is visible.
5. Clarify the draft and examples with no production code or dependency.
6. These are ordinary commands on workstations and hosted installations.
7. No existing shortcut validates every destination or models a failed
   optional lookup. The current general Repo parser allows another port.
8. Keep the exact-origin rule at the new transfer boundary. Defer any
   broader change to the previous parser outside that boundary.
9. For an optional link failure a clear warning and null URL suffice.

### Stage 7 push actor test

Astra confirmed the host and account changes at ee3ebc6 and found a
false positive in the disclosure check. The owner name also appears in
the destination. Keep the failed push as bob with reader access, grant
bob writer access and repeat the same command from a checkout bound
to alice. Require bob, alice/relay-core, the branch and the commit in
stderr. Restore reader access before the detached checkout. The fixture
and lint checks pass. This test needs the new CLI for live execution.

### HTTPS tooling rehearsal

The original tests/https_origin.py scenario passed on the disposable
Nginx host, including the untrusted-certificate denial, protected cookie
checks, private Git, package transfers and public clone. Its new
--tooling option reached account add and stopped with exit 2 on the old
CLI as expected. After integration the named account must check the
Git advertisement, clone and push a new commit using SSL_CERT_FILE
alone. Compare its URL and remote branch with an independent Git read.

### Stage 7 implementation and interrupted push rehearsal

All three reviewers agreed after the second pass at ee3ebc6 and
the actor check in 22e11df. Astra scored 8 then 9, Neon 7 then 9.5
and Opus 8 then 9. The isolated backend, CLI and web implementations
start from 99b5e6f. The parent owns the live, cross-version and HTTPS
checks and integrates the three branches into feat/research-workflows.

For a lost push response the local test server substitutes HTTP 502
after Git has updated the ref. A disposable real Git client reported
the 502. A fresh ls-remote found the exact commit and the test server
recorded one receive POST. The integrated CLI must exit 3 with
push_unverified and no PR link in the same case.

### Personal discovery storage and client choices

A lost push acknowledgement must not hide a change from the repository
switcher. Delayed recovery must not make that change newer than a later
comment. The [draft](../../docs/personal-discovery.md) records a digest
and time before each receive under the repository writer lock. It also
covers merge intent times, language coverage, versioned public pins,
0012 rollback and exact web and CLI routes.

I exercised the supervised Git adapter with an empty repository, a
private evidence ref and 100,000 synthetic packed tags. The evidence ref
left the empty digest unchanged. Listing and hashing 5,900,000 bytes
took 47.83 ms on this host. After deleting one tag, the list contained
99,999 entries and the digest changed. The tags all pointed to one
object. This measures ref enumeration and hashing on a warm filesystem,
not an upper bound for large pushes or loose refs.

### Cross-version tooling and personal discovery rehearsals

The new restore check migrated a disposable copy using the archived
a3b507d host. Both unbound clients read identical repositories, issues
and pulls. The pre-implementation client returned local usage for
schema, as expected. After integration the new client must reach the
old server, report 404 for schema and named account setup, save no
profile and retain the unbound path. Test projections after upgrade.

The opt-in --personal scenario created 26 public repositories using a
browser session and starred them from a second account. It reached the
first library command, which the older CLI rejected as expected. The
fixture checks passed. Once implemented, run the case through paging,
the 15-row switcher, case-insensitive language detection, README choice,
12 external pins, receipt replay and public biography withdrawal.
Check that a private source yields no Feed signals, publishing it adds
the expected suggestion, starring it removes the suggestion and a tag
deletion updates the switcher.

### Web links on the pre-tooling server

Integrated the isolated web commit 0e48abc at c4a4368 after verifying
the base, scope and clean branch. Removed its merged worktree and
branch. The worker passed all 170 Chromium scenarios. The integrated
checkout passed typechecking, 34 unit tests and the production build.
The existing module directive and bundle size warnings remain.

I served that build from the unchanged a3b507d backend with a private
repository, the branch fix/http and a filename containing a space and
a Greek letter. In headless Chromium, sign-in preserved the link and
highlighted line 2. The clone and PR commands matched the test origin,
IDs and destination. After a push, links with and without a line
showed a branch movement notice and no stale highlight. Deleting the
branch preserved the missing selection and disabled submission.
I inspected the desktop notice and 320px checkout, line and missing
branch captures. The integrated CLI still has to generate these links.

### Stage 7 catalog and legacy client results

Integrated the backend commit 7e4fc31 at 3d4f481 after checking its
base and scope. Removed the clean merged worktree and branch. All 13
focused Django tests and migration drift checks passed in the parent
checkout. The worker reported 246 passing tests and 25 optional skips.

An independent resolver check expanded 100 URL patterns into 121 paths.
The 32,891-byte public catalog matched all 82 GET and 62 POST operations,
including the nine general read exclusions and 14 general writes. The
checker rejected five malformed descriptors. I ran the pre-tooling CLI
against the new local host with two private repositories, a real branch
comparison and an issue. All three plain lists matched. Projecting one
field on each returned the same values, with the documented reverse
repository order. Revoking the token denied identity, repository and PR
list requests. Combined acceptance awaits the new CLI.

### Pinned directory recovery

Sol reviewed the integrated backend and web changes at 3d4f481. The
catalog, identity and list contracts passed static inspection. A Code
link with a saved revision lost its movement warning if a push removed
the directory. The new Chromium test first showed only path_not_found.
Moved the file view's branch check into the shared error component.
Pinned directories now get the same explanation and link back to their
branch. Tag reads stay independent.

The first typecheck caught a leftover unused variable. After removing
it, typecheck, formatting, production build and all 41 tooling, search,
code search and distribution Chromium tests passed. I also pushed the
deletion to a disposable live server and inspected the resulting warning.
Sign-in, branch selection, command text, line highlighting and handling
of a deleted branch passed against the integrated web and backend with
the earlier CLI supplying the test setup.

### Stage 7 client review

Merged the clean CLI commit 1254126 at c580a1f after checking ancestry
and scope. Removed its merged branch and checkout. The integrated 163
CLI tests, offline upgrade and restore checks, live Git and browser
tooling checks and Nginx HTTPS checks passed. The real server recorded
Bob's push to Alice's renamed repository. A dropped response left the
commit reachable but the client withheld the new PR link. The advice
checks passed with three local TLS stand-ins and three manual handoffs.

Sol identified three paths to reproduce. A hashed CA directory can
authenticate doctor while a clone fails. A malformed single-page search
cursor can reach scripts as success. Interrupting pagination loses the
restart point and scripted diagnostics. Expect consistent HTTPS trust,
a rejected malformed cursor and JSON with the original restart point.

Reproduced the CA and cursor defects with a disposable HTTPS Git
service and a ranked response containing next=false. The reviewer
also identified an ambiguous Git remote failure, a launch interrupt
and replacement of a staging name during cleanup.

1. A user can cancel while Git starts, or clone under a shared parent.
2. The process could still push, or cleanup could delete another tree.
3. Published changes and deleted files can cause irreversible damage.
4. Neither outcome is evident from an interrupted command.
5. The fixes stay within the Git adapter and add no dependencies.
6. Timing is rare but carries a high cost.
7. Name checks leave a gap before removal and process setup.
8. A pinned checkout and deferred signal keep normal behavior intact.
9. A warning cannot prevent either operation.

The CLI now carries private trust directories into Git, distinguishes
unconfirmed pushes from explicit rejections, registers process cleanup
before acting on cancellation and only removes checkout contents through
the open private directory. Single-page reads validate numeric cursors.
Interrupted aggregation keeps its initial cursor and emits JSON.

After these changes 169 CLI tests, the tooling and advice Chromium
checks, HTTPS and offline restore passed. The second Sol review found
that a decreasing search cursor could still skip a repository and an
output error could lose the restart point. Both tests failed before the
fix. General and dedicated search now use the same last-scanned ID
check. Flushing the complete output stays inside error handling. A
pending cancellation also wins if launching Git fails.

This host uses OpenSSL for Git. Tested a hashed directory and a PEM file
separately. Other TLS backends may handle directory lists differently.
Documented the portable setup. Combining certificates ourselves risks
changing which certificates an operator trusts.

After the final corrections, 24 tooling tests and 20 discovery tests
passed. Formatting, lint, integrated headless Chromium, Git, named
account HTTPS, package transfer and session checks passed again.
Added the tooling browser scenario to the standard check script.

## Personal discovery and repository navigation

The [contract](../../docs/personal-discovery.md) covers F1–F4, F6 and F7.
The last verified application is 28b018c. Use the later council-approved
commit with the agreed contract and [examples](../../docs/fixtures/personal-discovery.json)
for all three isolated implementations. Preserve old routes and formats.
The first release of Tags, Releases and review advice covers F8 and F5.

- Backend owns backend/ including migration 0012, catalog, settings,
  transaction guards, pins, library queries, recent changes, Feed,
  overview and refresh_discovery. Test the six discussion sources,
  permissions and suppression of hidden details, version and retry
  races, publication, interrupted push recovery, timing of a reconciled
  merge and snapshot and scan limits against Git. Include mixed pushes,
  tag-only and forced changes, deletes, rejected and unchanged pushes,
  failed observations, missing branches and simultaneous visibility edits.
- CLI owns cli/ including its guide and tests. Support ordinary named
  credentials and scoped reads, exact pin retries, coverage reporting,
  verified order, terminal-safe output, old-host diagnostics and general
  single-page reads with the new catalog descriptor.
- Web owns frontend/ and its tests. Use the frontend design pass above.
  Keep filters and page on sign-in and return. Keep the pin selection
  across searches and conflicts, explain the biography change and verify
  focus and dismissal of the switcher. Test desktop and phone layouts,
  keyboard use, lost acknowledgements and access changes. Keep existing
  branch, tag, file and review links usable. Test the unfiltered fallback
  and errors on an older server.
- Parent owns documentation, scripts and root tests including the
  [live scenario](../../tests/personal_discovery.py). Run old and new
  clients against the appropriate hosts. Verify a populated 28b018c
  upgrade, refresh, guarded reversal and offline restore in disposable
  copies. Verify push interruption and recovery using a real writer.
  Repeat the protected long-history measurement. Check sign-in with
  saved filters, profile publication and withdrawal, language overlap,
  keyboard switching and README placement through the live web client.
  Confirm untrusted README content makes no external requests.

Use the existing two independent Sol reviews of the integrated work,
one for storage, access and recovery and one for both clients, followed
by a focused check of accepted corrections.

### Personal discovery compatibility and recovery probes

The opt-in upgrade check built a populated copy, published and starred
the repository with the 28b018c client and compared repository, star
and profile responses. It stopped at the new library command as expected
with the pre-discovery CLI. The restore script will include that baseline
when the new clients and service are integrated.

A test-only Git transport wrapper stopped the disposable application
immediately after Git returned. The client saw no success response.
The bare repository held the exact intended main commit. The test reached
refresh_discovery, which the previous release lacks. With the new release
check that refreshing twice preserves the original observation time and
indexes one Python file. The transport wrapper lives in tests only.

### First personal discovery review decisions

Astra scored the first draft 8/10. The profile now requires a fresh
eligibility check when pins disappear between reads. The live check
stars the oldest repository last, so sorting Stars by repository ID
would fail across the page boundary. Reject stale pin versions before
asking for new confirmation. Resolve older interrupted publications
with the previous release before migrating. Refuse reversal when a
fresh backfill would change the latest event, including a delayed
merge that would displace a newer discussion.

Opus scored the draft 7/10. The queue calls merges.reconcile directly,
so use that shared entry to check interrupted receives. Test a stalled
final snapshot and verify later pushes and queued merges stay blocked
until normal recovery succeeds or an operator accepts the missing time.
Test that --accept-gap cannot override a busy lock, a SQL error or a
merge problem. A second refresh must never invent a push time. Cover
a killed Git group with a surviving writer before reading the final
snapshot. Test that a failed visibility refresh withholds old estimates
and that a later refresh rebuilds them without affecting recency.

The language scan now specifies raw ls-tree bytes and regular modes.
Use source timestamps when inserting Activity summaries. One fixture
uses milliseconds. Keep the full stored precision for ordering.

Neon scored the draft 8.5/10. A library sort or page alone precludes
silent fallback to an older list. The CLI must check the entire page
envelope before reporting success, including for gp api. Verify malformed
cursors, out-of-range pages, legacy links and missing profiles. Cover
warnings on stderr, confirmation syntax and a stale replacement after
unstarring the last pin. The live scenario checks the resulting loss of
public biography access.

Preserve the ready-to-unready transition used by the existing search
race test. Remove invalid pins in the same transaction and test both
star uniqueness keys against SQL replacement. Keep estimates hidden
while a writer is unresolved. Test that an unchanged push restores the
same valid counts and that the filename .go adds no language.

### Personal discovery recheck

Astra approved b19a382 at 9.5/10 and Opus at 8.5/10. The shared
reconciliation check also runs on some receipt replays. Preserve those
receipts when a pending receive returns 503. Tell operators which
repository needs refresh_discovery. Skip the final read when the
baseline is unknown. The parent browser check at eb47175 withdraws
the last star after a guest reads the biography and before the guest
loads pins. It awaits live execution.

Require backend tests for the following recovery cases.

- A missing baseline needs no second snapshot after an ordinary push
  or restart. No new timestamp is inferred.
- A known baseline followed by repeated timeouts blocks ref writes.
  Both merge commands identify the correct repair. Test --accept-gap
  with a timeout, a busy writer, a SQL error and a non-timeout Git
  failure. Check retry of an existing receipt after recovery.
- Retain pending state while a surviving Git writer holds the lock.
- Refuse upgrade during a legacy unresolved merge. Refuse reversal
  when delayed merge verification would displace a newer discussion.
- A failed visibility refresh must hide the old estimate. Rebuild it
  without changing recency.

Neon approved b19a382 at 9.5/10. All three reviewers agree to proceed.
Use the commit containing this decision for the three isolated
implementations. It includes the recovery clarification at 8d56a4c
and an opt-in browser check at 3588dc5 for an older server. Use the
same timestamp representation as the existing Django SQLite writes
for whole seconds and fractional times. Check keyboard focus on opening
and closing Switch repository, and the Jump to files link.

### Personal discovery CLI and older server

The CLI worker passed 184 tests, Ruff and formatting at 86c3fee. Against
the unchanged 28b018c server, the old and new CLIs produced equal results
for repo list, starred, profile show, schema and a projected repository
list. The seven new reads and the pin replacement each exited 1 with
404 not_found. The CLI merged at e77b66d without changes. The restore
suite now covers these older-host responses. Live checks on the new
host also cover scoped reads, catalog descriptors and hidden estimates
after an interrupted receive. Those checks await the backend.

### Integrated discovery backend

The backend merged at c8aec17. The CLI and API agreed on all seven
reads and pin replay across 26 starred repositories. Two read tokens
for the same owner saw different profiles and pins according to their
repository scope. Unpublishing removed a pin and republication did
not restore it. The same live checks passed again after 0e8efae.

In the interrupted receive check the new branch survived, the language
count was unknown before repair and two refreshes retained the original
push time. The first protected topic push with 100,000 commits and
300,000 packed objects sent 457 request bytes. The lock was held for
121.2 ms and the request took 125.6 ms. The 65 MiB history sent 488
bytes with a 94.9 ms lock. A surviving writer blocked a second push
after restart. The retry succeeded once the writer exited.

Accepted all four first-round backend findings. Tests reproduced the
incorrect 413 for malformed IDs, the unversioned SQL insert, a filename
scan timeout reported as an operational failure and an unnecessary
second refresh when --accept-gap accompanied a missing baseline or
oversized ref listing. At ec77a36 the database consumes each ordered
replacement in a single versioned update and advances the version on
other deletions. At 0e8efae only accepting a timed-out final listing
skips indexing. A filename scan timeout now reports incomplete coverage.
Branch selection errors still fail.

The independent Sol recheck found no remaining blocker at 0e8efae.
All 50 focused tests and the full 305-test Django suite passed with
the operator sandbox enabled for the full run. Ruff, formatting and
migration drift checks passed. The interrupted-push and long-history
tests passed again after the fixes, including the expected 503 while
a surviving writer held the lock.

### Client review decisions

1. Applying filters and paging, retrying a failed switcher search and
   opening a regular README in an older encoding are ordinary paths.
2. Losing focus forces keyboard users to retrace navigation. The wrong
   README reason sends maintainers looking for a file type problem.
3. These are reversible costs. None writes data.
4. The focus loss is immediate. The encoding diagnosis looks plausible.
5. Use the existing result area, search input and overview tree. Expect
   about 30 production lines in the affected components, no new dependencies.
6. Every keyboard search loses focus. The other cases are less frequent.
7. No input validation can prevent a read outage or a supported Git blob
   whose contents are not UTF-8.
8. Keep the URL authoritative, preserve history and avoid a second Git read.
9. Targeted focus changes and one conditional explanation suffice.

### Final integration and verification

The web client merged at 6e5f37b. Headless Chromium reproduced all three
client findings before 8640ff0. The fix keeps advanced filters open,
moves focus to the search results and restores the switcher input on
retry. The README now distinguishes a regular file with invalid UTF-8
from a non-regular entry using the tree at the same commit.

The fresh Sol review confirmed the current-host paths, README and
switcher fixes and found that an older server's 404 still removed the
focused region. Reproduced it from a saved Stars cursor. At a0837e7 the
region stays mounted through that response. Enter submits the search,
Tab reaches the link to the unfiltered list and Enter restores the
project. Verified with fixtures and the actual 28b018c server.

All 37 web unit tests and 192 Chromium tests passed on the final build.
The production build and typecheck passed with the known Vite bundle
and module directive warnings. All 184 CLI tests passed on the integrated
CLI source. The backend result above covers the final backend source.
Reused those results after the browser-only fixes. All nine archive
upgrades and offline restores passed with browser checks. The standalone
upgrade path also passed. The existing live collaboration, review,
distribution, automation, integrations, advice and tooling checks passed
after integration.

On the final build a signed-in user found a project outside the first
25 stars and 15 recent entries. A guest lost access to the biography
when the last pin disappeared between reads. At 320px the user added
an owned project and a star, moved the star first and confirmed public
visibility. Both the owner and guest read that order with their own
permissions. Saved searches, Feed, README position, keyboard switching,
push and tag deletion passed against the live host.

All 31 implementation and repair tips are in feat/research-workflows.
Only the primary checkout remains. No external deployment, provider
request with real credentials or publication was part of acceptance.
Browser coverage used headless Chromium, simulated phone widths and
CSS zoom. Physical touch, screen readers and other browser engines
remain unverified. The existing branch dropdown can clip the last
character of main in Chromium. Its title retains the full name.
