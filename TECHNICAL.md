# Operating Git Platform

[First use](README.md) · [CLI reference](cli/README.md) · [Development guide](DEVELOPMENT.md)

Use this guide to run a single Linux installation. For daily work, see
[repository access](#give-a-reviewer-access), [the merge queue](#run-the-queue),
[mirrors](#run-a-mirror) and [workflows](#run-checks-on-a-branch-or-pull-request).
After setup, plan how you'll [back up the installation](#back-up-the-installation)
and [restore it offline](#restore-an-offline-copy).

For a persistent host, follow the [Docker Compose and systemd guide](wiki/deployment.md).
It covers [first setup](wiki/deployment.md#before-you-start),
[repository timers](wiki/deployment.md#repository-timers) and
[switching deployment methods](wiki/deployment.md#upgrade-or-switch-deployments).
The foreground commands below assume a native checkout. For Compose, use
the [container equivalents](wiki/deployment.md#docker-compose).

## Select the installation

Keep `GIT_PLATFORM_DATA` on local storage, outside the checkout and any
web root. Use an absolute path, private to the service account, with mode
`0700`. Keep all stores on the same filesystem. Never serve this directory
as static files. The application must handle Git requests.

The default is `$HOME/.local/share/git-platform`. Use the same absolute
path for the server, every worker and every administration command.
A different directory can initialize an empty installation. Check the
setting before creating accounts or recovering data.

## Create the first account and start the host

Complete [checkout setup](DEVELOPMENT.md#set-up-a-checkout) first.
Stay in the same Bash shell at the checkout root. The example creates
`alice` once and starts a local server. The password prompt hides input.

```bash
cd backend
read -rsp 'New password for alice: ' password
echo
printf '%s\n' "$password" | uv run --locked python manage.py create_user alice --password-stdin
unset password
uv run --locked python manage.py serve --port 8000
```

Open [the local site](http://127.0.0.1:8000) and sign in as `alice`.
Keep the terminal open. For later starts, select the same installation
and repeat only the `serve` command from `backend/`. Most examples below
run from that directory. Replace repository ID `7`, usernames and project
names with the ones you intend to manage.

## Remote access

Keep plain HTTP on `127.0.0.1`. For remote use, put a TLS proxy on the
same trusted host. Set `GIT_PLATFORM_HTTPS_ORIGIN` to its HTTPS origin in
the server and each CLI shell. Unset `GIT_PLATFORM_URL` on those clients.
Use the [proxy checklist](wiki/identity.md#operator-checklist) before
opening access. Preserve the original host and port, allow Git request
bodies up to 64 MiB and keep credentials out of logs.

## Give a reviewer access

For existing accounts, owners can use **Settings → General** to grant
access and check the audit history. A reader can fetch, browse, search,
file issues, comment and start line discussions. A writer can also push,
open pull requests and manage issue links and state.

To create an account for Bob and grant reader access, run the following
from `backend/` with the same data directory.

```bash
read -rsp 'New password for bob: ' password
echo
printf '%s\n' "$password" | uv run --locked python manage.py create_user bob --password-stdin
unset password
uv run --locked python manage.py grant alice/relay bob reader
```

Remove the direct grant with `uv run --locked python manage.py revoke alice/relay bob`.
Check Bob's teams too. He keeps the strongest remaining role. Use
`uv run --locked python manage.py revoke_token alice` to revoke Alice's
issued tokens, then unset `GIT_PLATFORM_TOKEN` in the client shell.

Owners can inspect grants, manage teams, decide requests and read the
audit history with the [CLI](cli/README.md#request-and-manage-access).
For automation, issue a repository token from Account. A read token
can fetch code but cannot comment. A write token loses push access if
the user becomes a reader. Neither can change access settings.

### Account tokens and recovery

Use a repository token for a single project. An account token carries
the account's full permissions. Only issue one when those permissions
are needed. In a private terminal, from `backend/`, run
`uv run --locked python manage.py issue_token alice`. Store the printed
value securely. Keep it out of URLs and shell history.

To check access with that token, use a second Bash shell at the checkout
root. Check the configured host first. The local default is
`http://127.0.0.1:8000`.

```bash
read -rsp 'Paste the issued token: ' GIT_PLATFORM_TOKEN
echo
export GIT_PLATFORM_TOKEN
backend/.venv/bin/python cli/gp.py repo list
```

To check which account and host will receive a push, run
`backend/.venv/bin/python cli/gp.py auth status`. For a read-only check
of repository access and Git connectivity, run
`backend/.venv/bin/python cli/gp.py doctor alice/relay`. If you use
several accounts, [bind a checkout to a named account](cli/README.md#pick-an-account)
to keep work and personal credentials separate.
Run `unset GIT_PLATFORM_TOKEN` when finished.

If the response to token creation goes missing, check the issuance ID
in Account and revoke the matching token before replacing it. The value
is shown only once. If an account holder loses both their password and
recovery code, verify their identity before running
`uv run --locked python manage.py issue_recovery USER` from `backend/`.
Pass the replacement code privately. Completing recovery signs the user
out everywhere and revokes their tokens.

## Work from the command line

Run these examples from the checkout root after [selecting the account](#account-tokens-and-recovery).
Replace the example repository, issue, pull request and attempt IDs with
your own. Check `gp auth status` before making a change.

### Find and follow work

After sign-in, Repositories opens with your memberships ordered by last
change. Stars opens with your most recent star first. Both search the
whole list before paging. To find starred Python projects owned by
others with changes in the last 30 days, run

```bash
backend/.venv/bin/python cli/gp.py library stars --ownership others --language python --days 30
```

Language estimates count recognized file extensions. Projects without
an estimate appear in the coverage count and may be missing from a
language search. Feed suggests unstarred projects that share languages
with your own public repositories. Each result shows the overlap.

**Switch repository** lists up to 15 projects from your memberships and
stars. A branch or tag change, verified merge, release, new issue, pull
request or discussion can move a project up. Opening it leaves the order
alone. Search the switcher to find an older project. On a branch, use
**Jump to files** to skip the README and reach the tree at the same commit.

Open Explore to filter public repositories by owner or name. Use code
search to look across repositories you can read. Each page covers up to
five repositories. Originals appear before visible forks on that page.
A symbol search matches whole words. It marks likely definitions using
the surrounding text, so a reference may be mistaken for a definition.
Check the branch and commit before editing.

Star a repository to follow its activity. Members can see who starred it.
Activity includes contributions in your memberships and readable starred
repositories. Inbox keeps a separate list of notifications you can mark
done. Select a contributor's name to see their profile and work visible
to you. Anyone who can view your profile can read its biography.

**Your first pin can make your profile and biography public**, even if
you have no public projects or contributions. From Account, pin up to
12 public repositories you own or have starred, including other people's
forks. Making a repository private removes it from every profile.
Unstarring someone else's project removes it from your pins. To feature
it again, add it back explicitly.

Writers can use Projects to move issues and pull requests through triage,
planned, active and done. Moving a card to done leaves the underlying
issue or pull request open. Close or merge it separately.

### Trace a change from an issue to a line

Search a branch for a literal string. Results include the commit, path,
line number and matching text. A search that exceeds 200 matches or the
512 KiB output budget requires a narrower query.

Use the repository ID from `repo list` in place of 7. The last command
links issue 1 to pull request 42 in the same repository.

```bash
backend/.venv/bin/python cli/gp.py search 7 --ref fix/http --query 429
backend/.venv/bin/python cli/gp.py issue create 7 --title 'Check the retry limit'
backend/.venv/bin/python cli/gp.py issue link 7 1 pull 42
```

An issue can have one parent and multiple blocking issues. Closing a parent
leaves its children open. A blocking link records a dependency without
preventing closure.

Line discussions store the original excerpt and commit IDs. A later push
can make a thread outdated. Replies and resolution still refer to the
original line. The repository owner, discussion author and thread starter
receive relevant activity in their inbox. Your own actions never notify
you. Reading a notification leaves it in the inbox until you mark it done.

### Check a merge result

Only an administrator can record a manual check. Verify the actual test
result before doing so. Closing a pull request cancels waiting work.
Reopening starts a new review.

An attempt ID means the server received the request. Use it to check the
outcome, including after a lost response. For example, from the checkout
root, inspect attempt 19 for repository 7 with the following command.

```bash
backend/.venv/bin/python cli/gp.py merge show 7 19
```

A verified result matches the recorded commit, tree and parents in Git.
Reachability tells you whether the target still contains that commit in
its history. A later commit may have reverted the change.

### Publish a repository

**Publishing also exposes release assets and packages.** Inspect all
reachable history, including deleted files, before confirming.

Publishing makes all reachable branches and their history, issues, reviews,
visible discussions, published fork revisions and project boards readable
without signing in. Review that content first. To publish
alice/relay, replace 7 with its ID and confirm its full name.

```bash
backend/.venv/bin/python cli/gp.py repo show 7
backend/.venv/bin/python cli/gp.py repo visibility 7 public --confirm alice/relay
backend/.venv/bin/python cli/gp.py --anonymous explore
```

Signed-in visitors can request reader access. Making the repository
private again stops future guest reads. Anyone who already cloned or
forked it keeps their independent copy.

## Run the queue

An operator can run the queue manually or enable a
[merge timer](wiki/deployment.md#repository-timers). From `backend/` with
the same data directory as the server, process up to ten waiting
attempts in repository 7.

```bash
uv run --locked python manage.py process_merge_queue 7 --limit 10
```

Keep the submitting credential valid until dispatch. Signing out can
block a job queued from that session. If two requests target the same
tip, the first merge changes it. Inspect the new comparison for the
stale request and submit it again after review.

## Run a mirror

Enable [operator connections or owner-entered HTTPS URLs](wiki/mirrors.md#network-and-configuration)
in both the web service and worker. Keep the operator file and the private
credential directory outside the installation backup.

**A preview contacts the remote and may send credentials.** An approved
sync may transfer all history reachable from selected branches and tags.
Review both endpoints before starting a worker.

```bash
uv run --locked python manage.py sync_mirrors 7
```

Schedule one invocation per participating repository. Even manual sync
and sync after push wait for the next scan. Check **Settings → Mirrors**
or `gp mirror list 7`. For an interrupted transfer the next run checks
the original destination. Other links due for a sync can also run.
If the result is uncertain, compare both copies before approving a
fresh preview. See [mirror recovery](wiki/mirrors.md#storage-and-recovery).

## Run checks on a branch or pull request

In **Settings → Automation**, validate a workflow, inspect the expanded
commands and publish it. Writers can start a branch job in **Runs** or
test a specific PR head in **Review and merge**. A protected branch can
require the latest attempt to pass on the current PR revision. A newer
waiting, cancelled or failed attempt blocks a merge even if an earlier
one passed. The [CLI guide](cli/README.md#publish-a-workflow) includes
an example definition and commands for submitting and inspecting jobs.

Execution is off by default. Starting the website never runs a job.
Use a Linux worker with a systemd user session, cgroup v2 resource
controls, unprivileged user namespaces, bubblewrap, system Python 3
and a filesystem supporting `renameat2` with no replacement. Check
what the worker makes readable under `/usr` before enabling it.
Each command sees that tree and the exported source read-only, has its
own temporary storage and runs without network access. Use a dedicated
host for trusted collaborators. The sandbox shares the host kernel.

From `backend/`, replace 7 with the repository ID. Scanning checks the
current branch and PR tips and due UTC schedules once. It can miss
intermediate pushes. Processing takes one waiting job by default and
accepts a limit of 1 to 8. Schedule the two commands independently if
you want recurring checks.

```bash
uv run --locked python manage.py scan_workflows 7
GIT_PLATFORM_RUNNER=1 uv run --locked python manage.py process_automation 7 --limit 1
```

Only members can read [run details and logs](wiki/runs.md#results).
Output appears after cleanup and final access checks. The host keeps
the first 256 KiB for up to 30 days. Keep secrets out of commands and logs.

### Private artifact storage

Stop older workers before migrating to 0017. Upgrade the server and
workers together before enabling [artifact declarations](wiki/runs.md#private-workflow-artifacts).
A worker that skips a declared file cannot mark a run successful.
Once a workflow declares an artifact, rollback requires the matching
offline backup.

Keep `$GIT_PLATFORM_DATA/artifacts` on the same private installation
available to the web process and the worker. The worker creates the
directories with mode 0700 and files with mode 0600. SQLite stores the
run, audience, digest and expiry. Keep both stores together for restore.

Set `GIT_PLATFORM_ARTIFACT_DAYS` to 1–365 days for new files (default 30).
`GIT_PLATFORM_ARTIFACT_BYTES` sets the per-repository quota in bytes
(default 134217728, maximum 1 TiB). A repository can retain 4,096 files
across member and space audiences. Lowering the quota preserves existing
files. Downloads stop at expiry even when workers are offline.

Schedule processing even on quiet repositories to reclaim disk space.
Each processing or reconciliation pass deletes up to 64 expired files.
If a backlog remains, processing defers waiting jobs until the next
pass. Metadata remains available to authorized readers after cleanup.

Migration 0027 lets [Actions jobs](wiki/actions.md#artifact-storage) store
artifacts in the same tables and directory. Uploads stage under
`artifacts/<repository>/staging/` and install under
`artifacts/<repository>/actions/`, both private. An upload in progress
counts toward the quota at its reserved size. `reconcile_actions` closes
expired or orphaned uploads and deletes their files. Reversing 0027 is
refused once an Actions upload exists; restore the pre-upgrade backup
instead. Migration 0028 adds a trigger check that stops an
`INSERT OR REPLACE` from displacing an existing artifact row. The sweep
of unowned files records its position in `sweep-cursor` files under
`artifacts/`, so each pass continues where the previous one stopped.
Migration 0029 adds the block list that signed uploads record and
makes artifact names unique per run attempt. It refuses to apply while
an open upload shares its name with another upload or artifact of the
same attempt; drain the Actions workers and run `reconcile_actions`
first. The artifact service is served at `/twirp/` and signed transfers
under `/_actions/runtime/blob/`; blob bodies may reach the 8 MiB file
limit instead of the 1 MiB request limit. Reversing 0029 is refused
while any artifact reservation exists.
Migration 0030 adds the Actions dependency cache. Archives live under
`caches/<repository>/entries/` and uploads in progress under
`caches/<repository>/incoming/`, both private; `sweep-cursor` files
under `caches/` record where the sweep of unowned files stopped. The
cache service is served at `/twirp/` and signed transfers under
`/_actions/runtime/cache/`, whose bodies may reach the 64 MiB request
limit. Caches are disposable: reversing 0030 drops the table, after
which the `caches` directory can be deleted.

### Recover interrupted jobs

After an interruption, stop the worker and run
`uv run --locked python manage.py reconcile_automation 7`. This checks
the recorded execution scope and workspace before cleanup. Investigate
unconfirmed ownership before retrying. Recovery never starts a job.
After a restore, keep scanning and execution stopped and add
`--cancel-waiting` to that command for each affected repository.
Recheck credentials, workflow definitions and requirements before
reenabling the worker.

## Review automated submissions

Owners choose **Hold**, **Allow** or **Decline** in **Settings → Integrations**.
Hold is the default. Declare the tool when opening an automated issue or
pull request. Follow the contribution from **Issues** or **Pull requests**
to see its status or withdraw it. An owner can inspect a held submission
and approve or reject it. Changing the policy to Allow leaves earlier
submissions on hold.

Approval publishes the proposal under the original sponsor's name with
the declared tool visible to readers. Logging out after filing in the
browser leaves the proposal usable. Losing permission, resetting the
password for a browser submission or revoking the submitting token
prevents approval. If a branch moves, inspect the new comparison and
submit it separately. The old proposal can still be rejected.

## Send events to an approved receiver

Delivery is optional. A repository owner can subscribe to issue and PR
openings, verified merges, release publication and completed runs.
Declared automated openings are excluded. A completed run can mean
cancellation before execution. The receiver gets IDs, event time and
a revision when applicable. Even these fields can disclose activity
in a private repository.

1. As operator, prepare the [destination file](wiki/integrations.md#selecting-a-destination)
   outside the data directory, web build and backups. Use mode 0600,
   a pinned address, a verified TLS hostname and a separate signing key
   per receiver. Set `GIT_PLATFORM_DESTINATIONS` to its absolute path
   for both the web service and delivery process.
2. As owner, confirm the hostname, audience and events in
   **Settings → Integrations**. Check the first waiting event after a matching change.
   A visibility change or destination rotation requires removing the
   old subscription and confirming a new one.
3. Verify [signatures, timestamp freshness and duplicate IDs](wiki/integrations.md#delivering-an-event)
   at the receiver. Only when ready to transmit, run one batch from
   `backend/` for the chosen repository. For example, repository 7 uses
   `GIT_PLATFORM_DELIVERY=1 uv run --locked python manage.py deliver_events 7 --limit 10`.
   Repeat on an operator-managed timer. Starting the web service alone
   sends nothing.

Inspect delivery history before retrying. An uncertain attempt may have
reached the receiver. A manual retry advances the next attempt and
retains the same delivery UUID. Each delivery gets at most four attempts
within 24 hours. The queue holds 1,000 outstanding events per repository.
If the missed count increases, reconcile the receiver against the host.
Removing a subscription stops waiting work. A transmission already in
progress can still arrive.

## Verify delayed Actions deployments

The deployment worker uses `deliver_deployments` and the environment's
pinned destination. To require signed job provenance, follow the
[deployment proof setup](wiki/actions.md#verify-a-deployment-after-the-job-finishes)
before enabling delivery. The receiver needs the public keys, the
installation's issuer and its own exact HTTPS URL. Only the delivery
worker needs the private deployment signing keys. Keep the transport
HMAC enabled. A signed ledger query can settle a lost reply even when
the worker cannot read its deployment signing keys.

## Ask a review agent

Review agents start disabled. To offer a signed-in tool and a direct
API, for example, start the server with
`GIT_PLATFORM_REVIEW_ROUTES=openai-codex,google-api`. The repository
owner then enables the desired choices in **Settings → Integrations**.
The [review guide](wiki/review-agents.md#choosing-a-route) lists all six
choices. Keep provider keys off the server.

In **Review and merge**, open **Ask a review agent** and choose a route
and model. Run the copied preview command from a trusted installation.
Check the account, both commits, the exact patch and the omissions.
Only proceed if you can share that code with the provider.

- Direct API runs require the reviewer's own API key and confirmation
  of the preview digest. Use a new output file in a private directory.
  If the request fails, check billing before trying again. An empty
  file means the client reserved the name without saving a full answer.
- For Codex, Antigravity or Claude Code, confirm the handoff and paste
  the prompt into your own signed-in session. Check the account, model
  and billing there. The CLI leaves that step to you.

Read and edit the answer locally. Only `gp advice share` publishes text
to repository members under your name. It cannot approve a pull request
or pass a required check. Turning a route off preserves earlier advice
and receipts. After a restore, review the saved repository choices before
re-enabling any route on the server.

## File limits and withdrawal

For scripts, issue a package token in Account with download or publish
access to one repository. The issuer must retain the necessary access.
See [package token examples](cli/README.md#use-a-dedicated-package-token).

Files must be 1 byte to 16 MiB each. A repository can store 4,096 active
files totaling up to 1 GiB. Each member can upload up to 128 MiB of
discussion files per repository. Downloads check the file length and
SHA-256. The CLI saves to a new path on Linux using a hard link. Choose
a filesystem that supports hard links. After a lost upload response,
retry with the original request ID and digest printed by the CLI.

### Withdraw a file

**Withdrawal is permanent on this installation.** It cannot recall
existing downloads or guarantee secure erasure. Rotate any exposed
secret. This command applies to release assets, packages and issue or
pull request attachments. Use the space's Files view for private uploads.

Stop the host and queue. Get the repository ID, **file ID** and SHA-256
from the file details. A package ID identifies a different record.
From `backend/`, with the correct installation selected, run

```bash
uv run --locked python manage.py remove_file REPO_ID FILE_ID --sha256 DIGEST
```

Keep the command's output in a private record outside the installation
and its backups. Withdrawal frees quota and blocks further downloads.
It preserves metadata, the original receipt and reserved asset names
and package versions.

An old backup can restore the bytes. Before restarting, compare the
restored files with your withdrawal record. Repeat the command for each
matching file. It is safe to repeat with the same identifiers and digest.
Investigate a mismatch before reopening access.

## Back up the installation

1. Stop the server with Ctrl+C or SIGTERM. Stop timers, workflow scans,
   runners, event deliveries, mirror workers and merge processing. Allow
   up to 75 seconds for Git work to finish. After a forced stop, check
   for remaining Git processes and verify the repository state.
2. Copy **all** of `GIT_PLATFORM_DATA` together, including hidden files,
   keys, database, any remaining `-wal` and `-shm` files, Git repositories
   and pending work. Include `format-2`, the reserved `platform.sqlite3`
   directory and any `hybrid`, `spaces` and `artifacts` stores.
3. Protect the backup like the live installation. Keep external receiver
   and mirror credentials and the file withdrawal record separate. Verify
   the copy opens with the same release in an isolated offline directory.
   Keep the original until you have verified the replacement.

## Upgrade an existing host

When you install a future update with Compose or systemd, use the
[deployment upgrade steps](wiki/deployment.md#upgrade-or-switch-deployments)
with the checks below.

Start with a verified [offline backup](#back-up-the-installation). Keep
writers stopped. If a merge is still publishing or needs recovery,
[reconcile it](#recover-an-interrupted-merge) with the build that started the
merge before you change the code. Check for collisions in the reserved
`refs/git-platform` namespace, including `refs/git-platform/proposals`.
If a migration reports a collision, preserve the affected repository
and inspect the refs offline.

Set `GIT_PLATFORM_DATA` to the original directory. For a foreground host,
check the path before running `./scripts/setup.sh` from the new checkout root.
Skip account creation when restarting the server. Leave the reserved
`platform.sqlite3` directory in place. For a database from a development
build that used a file at that path, see the
[storage conversion steps](DEVELOPMENT.md#convert-a-development-database).
Verify repository names, access and branch tips, then
[refresh discovery](#refresh-discovery-after-an-upgrade-or-restore).

Use the complete pre-upgrade backup with its matching release for rollback.
Development builds without token scopes may give tokens wider access.
Reversing a migration can also lose names, fork submissions, approvals,
files, jobs, delivery history, pins, advice or receipts.
The [migration checks](DEVELOPMENT.md#upgrade-and-rollback-checks)
explain when reversal is refused.

## Restore an offline copy

A backup can restore old passwords, revoked tokens, withdrawn files and
access that an owner has removed. It cannot undo earlier public disclosures,
remote pushes or event deliveries. Keep the host and timers offline until
you have checked the restored state.

1. Restore the entire copy to a fresh private directory. Set
   `GIT_PLATFORM_DATA` to that path. Leave `GIT_PLATFORM_REVIEW_ROUTES`
   unset and keep execution and delivery disabled. Use the commands
   available in the restored release.
2. From `backend/`, disarm the restored services before starting any worker.
   This seals private spaces and revokes grants, pauses mirrors and voids
   their approvals, and retires event subscriptions. If another process
   holds a lock, stop it and repeat the affected command.

   ```bash
   uv run --locked python manage.py disarm_spaces
   uv run --locked python manage.py disarm_mirrors
   uv run --locked python manage.py disarm_deliveries
   ```

3. For each affected repository, follow the [Hybrid checklist](wiki/hybrid-guide.md#operator-checklist)
   and run `uv run --locked python manage.py reconcile_spaces 7`.
   Treat any previously authorized export as potentially public.
   Run `uv run --locked python manage.py reconcile_automation 7 --cancel-waiting`
   before restarting scans. Resolve [fork submissions](#recover-a-fork-submission)
   and [interrupted merges](#recover-an-interrupted-merge), then
   [refresh discovery](#refresh-discovery-after-an-upgrade-or-restore).
4. Verify visibility, grants, team membership, requests, old repository
   names, Git refs and comments. Compare stored files with the separate
   [withdrawal record](#withdraw-a-file) and reapply withdrawals before
   reopening access.
5. For each affected account, run `uv run --locked python manage.py revoke_token USER`
   and `uv run --locked python manage.py changepassword USER`. Changing
   the password invalidates old browser sessions. Replace restored recovery
   codes with `uv run --locked python manage.py issue_recovery USER`.
   If the affected accounts are unknown, rotate credentials for all of them.
6. Review workflow definitions, credentials, held submissions, sharing
   rules and saved review routes with the owners. Earlier advice remains
   readable with routes disabled. Check uncertain deliveries with receivers.
   Owners must subscribe again and review both ends of each mirror before
   approving a fresh preview. Restart only the services you have checked.

### Recover a fork submission

If a PR shows a pending revision after an interruption, keep the database
and bare repositories together. Stop the host and workers, preserve an
offline copy and run the following command from `backend/` for the upstream
repository, here ID 7.

```bash
uv run --locked python manage.py reconcile_proposals 7
```

Reconciliation verifies the saved pack and the published ref. If the
repository is busy, wait for the writer to finish and retry. If a
digest, ref or lock is inconsistent, keep the project offline. Preserve
the evidence and compare it with a known good backup before any repair.
Verify the submitted commit in the upstream repository before reopening
traffic. Never substitute the current fork tip.

### Refresh discovery after an upgrade or restore

After checking merge recovery, run
`uv run --locked python manage.py refresh_discovery --all` from `backend/`.
This rebuilds language estimates and checks for interrupted pushes.
Repeat it periodically to catch missed scans. A scan that exceeds the
[filename limits](wiki/personal-discovery.md#language-coverage-when-a-scan-stops)
leaves the estimate unknown. A busy repository or an operational failure
returns a nonzero exit status. Retry one repository by replacing `--all`
with its ID.

If a push stopped after Git updated the refs, refresh compares the saved
and current refs under the writer lock. It never repeats the push.
If the final comparison repeatedly times out, an operator can run
`uv run --locked python manage.py refresh_discovery 7 --accept-gap`
for repository 7. This retries the comparison first. On another timeout
it keeps the previous known change time, discards the language estimate
and lets later writes proceed. The push time is lost. Run a normal
refresh again to rebuild the estimate.

### Recover an interrupted merge

With the host and queue stopped, ensure that no Git writer is still
running. Preserve a complete copy of the installation. From `backend/` run
`uv run --locked python manage.py reconcile_merges 7` for repository 7.
It checks the target and the saved source and result refs before
completing the record. A busy repository may still have a writer.
Wait for it to finish and retry.

For `recovery_required`, record the repository and attempt IDs. Keep the
repository offline while you compare its refs and any prepared Git locks
with the saved evidence and backup. A parent process exiting does not
establish that a lock is abandoned. Leave ambiguous refs intact. After
resolving a confirmed abandoned lock, run reconciliation again. Restore
a consistent backup if the evidence cannot be reconciled. Verify the
result and current branch before accepting pushes.
