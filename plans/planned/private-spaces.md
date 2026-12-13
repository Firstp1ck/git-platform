# Private work in a public repository

A maintainer wants to share a branch, an upload and a pull request with
two colleagues. Everyone else, including another writer on the public
project, should see the same project they saw before. A colleague can
review a fix without gaining the right to change the public project.

Integrated and verified on `feat/research-workflows`. The implementation
at `354a428` and [operator guide](../../docs/hybrid-guide.md) cover the
three repository modes and approval of selected files. The existing
Public and Private modes retain their contribution workflows.

## Confirmed direction

The user proposes three repository modes at creation and in Settings.
Keep Private and Public behavior unchanged. Only Hybrid uses the gateway.
Evaluate the [transition rules](../../docs/private-spaces.md#changing-an-existing-project)
with the council, including how to retain sealed work, keep older clients
usable, prevent older servers from bypassing policy and avoid any interval
of uncontrolled publication during setup or recovery.

The user wants maintainers to select any named account or team. Access
applies only to the chosen work. A server-side gateway between Git push
and the platform must check and apply permissions, including when private
work reaches the public project. Extend the existing `gp` command with
the setup, inspection, sharing and publication workflows of a forge CLI.
The same decisions apply to the web client. The CLI cannot grant itself rights.

Ordinary `git push` must work without `gp`. Once a maintainer has confirmed
a sharing rule, the gateway **automatically publishes matching files**
on each eligible push, including a push containing both private and
public files. The original commit remains private. No per-push approval
is required. Use `gp` and the web UI to configure, preview and confirm
the rules and inspect each result.

## Product decisions to review

- Start in the repository. From the branch menu, file upload or new PR,
  select **Private**. Choose an existing **Private space** or select
  people for a new one. Keep the project breadcrumb, a visible lock,
  the space name and **Who has access** on every screen. A branch and a
  review that belong together should take one sharing decision.
- A space is the unit of access. A one-off upload for a different audience
  can create a separate space inline. Nobody needs to create a second
  visible project. Members can keep several branches, private source
  files, uploads, PRs and their conversations together. A narrower
  selection for one file requires a separate space. Private paths must stay out of new public commits. A file already published cannot be made secret
  by changing a label or deleting it in a later commit.
- Show the actual people and roles before sharing. Say explicitly that new
  members can read **everything already in that space**, including earlier
  commits, deleted Git files and review conversations. Offer **Start a
  separate space** when the intent is to share only something new.
- Example: Ana owns a public project. She appoints Ben as a co-maintainer
  and creates a space with him as manager and Eve as reviewer. Ben can share a test build there. Dan, a
  public writer omitted from the list, sees no private titles or badges.
  To send just that build to Lee, Ben chooses a new audience and sees
  which bytes and filename will be copied. Lee gets no branch history.
  Require an explicit copy decision covering both audiences.
- Support a fresh private checkout, branch pushes, file browsing and
  review from the CLI and web. In a private context, creation stays
  private. Losing access must never fall back to a public write. A public
  PR is a separate result of the pre-approved rule. Public visibility
  starts when the gateway publishes it, before the PR is merged.

The proposed mechanics for mixed pushes and ordinary Git are in the
[gateway design](../../docs/private-spaces.md#push-gateway). Challenge
the plan with one push containing a public fix, a private document and a
private file deleted in an earlier commit. Identify exactly what a plain
Git client receives and when the public project can see each object.

## What already exists

At `275f6b9`, [repository permissions](../../backend/hosting/access.py)
combine ownership with individual and team roles. There is no distinct
co-maintainer permission. Team membership itself grants repository access.
[Discussion attachments](../../backend/hosting/distribution.py) share a
member audience. [Git transport](../../backend/hosting/transport.py) uses
a repository-wide object database. Existing [fork proposals](../../docs/community.md)
deliberately publish an entire ancestry. That operation must never take a
private space as a source.

### Related products and the proposed difference

- [GitHub temporary private forks](https://docs.github.com/en/code-security/tutorials/fix-reported-vulnerabilities/collaborate-in-a-fork)
  support selected collaborators fixing a security issue.
- [GitLab confidential work](https://docs.gitlab.com/user/project/merge_requests/confidential/)
  puts the branches and merge request in a private fork.
- [Gerrit private changes](https://gerrit-review.googlesource.com/Documentation/intro-user.html)
  limit review visibility and document how ancestor commits affect sharing.
- [Azure Repos](https://learn.microsoft.com/en-us/azure/devops/repos/git/branch-permissions?view=azure-devops)
  offers branch permission settings for users and groups.

The proposed benefit is choosing the same small audience for code, files
and reviews from the public project's familiar controls. These precedents
rule out a blanket claim that private development is new.

## Decisions for the first council

Each reviewer should trace the example above, challenge the recommended
approach and give a concrete alternative where it fails. Review the
[design notes](../../docs/private-spaces.md) against the actual code.
Record disagreements, required revisions, status and confidence. Recheck
the revised proposal with fresh readers before parallel implementation.

1. **Architecture and access.** Which rights should the project owner,
   co-maintainers, space managers, contributors, reviewers and recipients
   have? Consider team changes, historical access, newcomers, credential
   scope and the public project becoming private and public again.
2. **Storage and recovery.** Prove isolation from public Git, public
   projections and older binaries. Compare separate data with reuse of
   existing review code. Challenge the publication transaction, failed
   pushes, restores, limits and the revocation boundary.
3. **User workflows.** Walk through one upload, a long-running branch,
   a new reviewer, mobile sharing, an accidental wrong audience, CLI
   checkout, and public release. Identify any confusing or irreversible
   default. Decide which operations need a new audience or confirmation.

## Implementation sequence

1. Establish the authorization and disclosure rules first. Check a real
   disposable Git history and one end-to-end private upload with membership
   removal during a transfer. Demonstrate rejection through legacy routes.
2. Freeze request, error, receipt and permission examples and an upgrade
   baseline. Partition backend, CLI and web work into isolated checkouts
   from the same approved commit. The parent owns live acceptance, old
   client checks, operator guidance and integration. Cover branch creation,
   a separate checkout, file uploads, private PRs, comments and review.
3. Verify automatic publication through the gateway. Keep private reviews usable
   when publication is unavailable. Require public protections and
   new public approvals, and report exactly when the release becomes visible.
4. Run independent implementation reviews, then exercise the installed
   application with real Git, Waitress, SQLite, both CLI output modes and
   headless Chromium. Compare protected and public workflows, run crash
   recovery, populated upgrades, backup restore and previous clients.
   Update the feature comparison and user guide only for verified behavior.
   Archive the plan after integration and verification.

## Council and prototype record

Round one at `5c59c88` agreed on separate stores and held implementation.
Astra scored the design 6/10, Sol 7/10 and Neon 6.5/10. The revision
specifies a durable receive decision separate from public disclosure,
private Git credentials, explicit audience expansion, named publishing
writers, lock order, offline upgrade protection and sealed exits.
Whole-file release starts only from matching selected bytes and modes.
Anyone viewing the public URL continues to see only the public store.

The two disposable experiments in [private_history.py](../../tests/private_history.py)
and [private_http.py](../../tests/private_http.py) passed with real Git.
The latter used Waitress, the host adapter and a test staging wrapper.
Neither proves production recovery or permission handling. Exercise these
with the actual implementation and a populated upgrade before release.

Round two at `0f58f80` gave 9/10 from Astra and 8.5/10 from Sol, both
in agreement. Neon held at 7.5/10. We accepted all five concerns.

- Inspect each commit for valid history and types. Use net removals and
  opposite-side additions or edits for the conservative move hold. A
  transient draft absent at both tips does not block the mixed example.
- Issue a secret only in a password-confirmed browser session. A current
  user can renew consent for an existing write credential via gp or web.
  Fetch still works in the interim. Removal revokes the credential.
- Prepare an opaque public store before assigning the numeric repository
  ID. A held export releases its barrier. Private work can continue.
- Stage a private push under only its own space lock. Release it before
  taking the project then space lock for public admission.
- Use the space as the only private reader boundary. Keep public admission
  rules independent from other spaces. Require explicit decisions on
  whole-history expansion and copying a standalone file to a new audience.

The [wire contract](../../docs/space-api.md) and [examples](../../docs/fixtures/spaces.json)
are shared inputs for independent implementations. The first
[live scenario](../../tests/spaces.py) covers the old clone, a writer
outside the audience, mixed push, same-token consent, separate review,
file, removal and sealed exit. Only the examples have run at this point.
The backend owns the live gates on concurrency and storage, the clients
own isolated command and UI tests, and the parent owns cross-client,
restore and older-version acceptance.

Round three at `839d849` gave unanimous agreement at 9/10 from Astra,
Sol and Neon. Their confidence levels were 94, 90 and 94 out of 100.
The contract pins publisher rows and local filtering of the recent
status window. The live scenario now includes a transient draft and a
separate net move hold. The previous binary refused a disposable layout
with the legacy database path reserved. The browser scenario uses
the built app, the same live service and an excluded public writer.
The results below cover runtime permissions, recovery and compatibility.

## Implementation and verification

The CLI at `f57d467` joined the task branch at `1e50e72`. The full CLI
suite passed 216 tests after the review fix at `0821913`. The integrated
client read an existing public repository and schema on the previous
release at `8410442`. Explicit Hybrid creation failed there without
creating a differently configured repository.

The browser client at `9cd10d3` joined at `0631deb`. Sol approved the
web implementation after checking access loss, draft and receipt binding,
credential display, private reviews and file transfers. The isolated client
passed 45 unit tests and 233 browser tests. The integrated build passed
typecheck and a headless Chromium check on the previous server. It kept
Private as the default, reported unsupported Hybrid creation, preserved
the chosen mode and left the original visibility controls available.

The [live checks](../../tests/spaces.py) now compare the complete public
object set with old and new clones, including authenticated fetches by the
owner and a space contributor. They also cover co-maintainer delegation,
mode confirmation retries, a partial sealing decision and the ordinary
and JSON CLI output. The browser checks exercise all mode transitions
and exchange uploads in both directions with the CLI. The main check
and restore scripts include these scenarios.

The backend at `1504400` joined at `421b845`. Sol approved the access
implementation. The Git review and recheck found issues with large
histories and the order of recovery. We reproduced and corrected those
cases as recorded below. The final correction was verified locally
after the second review, with no additional review round.

### Verification on the integration branch

- With the runner enabled, `scripts/check.sh` passed 361 Django tests,
  216 CLI tests, 45 web unit tests, 233 Chromium tests, migrations and
  the live workflows including Discussions and PRs from forks.
- The multi-release restore run with Chromium completed. The previous
  release at `8410442` established the populated upgrade baseline. The
  old server refused the converted installation. HTTPS checks used
  loopback Nginx. Ordinary receives passed the interrupted-writer test.
- After the initial fixes, 33 focused tests passed including ordinary
  transport. After the final recovery change, 22 focused tests passed.
  The combined previous-release, large-history and live browser run
  passed at `354a428`. Reused the unaffected full-suite results.
- Checked the [54-task comparison](../../docs/github-research/feature-comparison.md),
  rating totals, local links, headings, formatting and Git whitespace.
  All tests used disposable data. No live installation was migrated.

Hybrid uses one audience per space, a single fast-forward branch per
push and complete selected text files. The public side accepts managed
review merges and refuses incoming fork PRs. Single Git transfers and
initial seeds still have a 64 MiB bound. A failed creation can leave an
unreferenced opaque directory for offline operator inspection.

## Problems

- Both Claude Code and Antigravity refused Opus due to usage limits.
  Sol took the storage slot. This is a degraded two-provider council.
- The community integration and two review rounds finished at `8410442`.
  The complete check script passed, including the enabled runner. Focused
  checks covered the final review fixes. Use that release for compatibility.
- Sol found that the ordinary 8 MiB response limit rejected valid private
  reviews. A loopback regression reproduced the failure with 550 comments
  of 16,000 characters each. Private PR detail now uses the same bounded
  allowance as ordinary PR detail. Sol approved the fix on recheck.
- The first browser upload assertion matched a selected filename before
  the transfer completed. Wait for the upload receipt instead.
- Staging repacked every previous commit on each push. Temporary stores
  now read their own destination's existing objects. A real streamed push
  also exposed a rejected Git flush probe. After fixing both, three 23 MiB
  pushes followed by a one-byte addition succeeded without adding any
  private objects to the public store.
- A rolled-back repository creation could leave a numeric directory behind.
  A retry requires an exact match to a fresh empty store and refuses any
  unexpected file. A separate opaque directory is used for Hybrid.
- Operator reconciliation missed interrupted public merges. Retrying a
  pending export first could also prevent the operator from recovering a
  merge. A test reproduced that failure. Recovery now installs authorized
  exports, reconciles public merges and rechecks pending exports in order.
  Two consecutive runs preserved the original merge and held the later edit.
