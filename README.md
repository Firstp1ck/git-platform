# Git Platform

Host Git repositories on one Linux machine. Sign in to create a private
repository, push a branch and review it in the browser or terminal.
Owners can grant access to people and teams or publish a repository for
anyone who can reach the installation. A [Hybrid repository](#share-private-work-in-a-public-project)
keeps selected branches, files and pull requests in private spaces.
Writers can merge or squash a reviewed change immediately or put it in a queue.

See the [feature comparison with GitHub](docs/github-research/feature-comparison.md)
for the differences by task and the research behind the changes.

The server listens on 127.0.0.1. Keep plain HTTP local. For remote access,
follow the [HTTPS proxy checklist](docs/identity.md#operator-checklist)
and configure the same HTTPS origin in the server and CLI.

## Install and start

Use Bash, Git with git-http-backend, uv, Python 3.13, Bun and Node.
Merge verification was tested with Git 2.56.1. Preserve the executable
bit on the server’s `backend/hosting/receive_hooks/update` file. It
protects an exact branch name while the branch is absent. The server
does not run repository-supplied hooks. The
[architecture guide](docs/architecture.md) explains the storage model.
Choose a private data directory outside the checkout. Setup creates it with
mode 0700 if it does not exist. Use the same setting for every server and
administration command. A fresh installation supports **Private**, **Hybrid**
and **Public** immediately. New repositories default to **Private**.

```bash
export GIT_PLATFORM_DATA="$HOME/.local/share/git-platform"
./scripts/setup.sh
cd backend
read -rsp 'New password for alice: ' password
echo
printf '%s\n' "$password" | uv run --locked python manage.py create_user alice --password-stdin
unset password
uv run --locked python manage.py serve --port 8000
```

Open [the local site](http://127.0.0.1:8000), sign in and create a private
repository named relay. Keep the server running. Use a second terminal at
the checkout root for the next commands.

## Push a branch

Issue an access token for Alice. Keep it out of Git URLs and shell history.
Git asks for the username and the token as its HTTP password. The CLI reads
the same token from the environment.

```bash
export GIT_PLATFORM_DATA="$HOME/.local/share/git-platform"
(cd backend && uv run --locked python manage.py issue_token alice)
read -rsp 'Paste the issued token: ' GIT_PLATFORM_TOKEN
echo
export GIT_PLATFORM_TOKEN
backend/.venv/bin/python cli/gp.py repo list
```

The [CLI guide](cli/README.md) covers browsing, issue tracking, reviewing
patches, notifications and retrying a submission after a lost response.

To check which account and host will receive a push, run
`backend/.venv/bin/python cli/gp.py auth status`. For a read-only check
of repository access and Git connectivity, run
`backend/.venv/bin/python cli/gp.py doctor alice/relay`. If you use
several accounts, [bind a checkout to a named account](cli/README.md#pick-an-account)
to keep work and personal credentials separate.

From a local repository with a main branch, push directly to the URL shown
on the Code page. Include a branch with at least one change relative to main.

```bash
git push http://127.0.0.1:8000/git/alice/relay.git main fix/http
```

Refresh Code, choose the branch and open **New pull request**. Select
fix/http as the source and main as the target. Review the files, then use
Discussion to leave a comment. If either tip moves, refresh the comparison
and review the new changes before posting.

## Read a list from a script

The [API catalog](docs/tooling.md#api-access-from-scripts) at
`GET /api/v1/schema` lists the operations, permissions, accepted fields
and paging rules. Anyone can read it. With an ordinary bearer token,
`GET /api/v1/account/identity` returns the username, scope and repository
ID if the token is restricted to one repository.

For example, `GET /api/v1/repos?fields=id,name&limit=10` returns up to
ten memberships, newest ID first. If `next` is 27, add `&before=27`
to the next request. Stop when `next` is null. Issues and pull requests
use their local numbers as cursors. A cursor still works if you omit
the number from the selected fields. Each page checks access again.

## Trace a change from an issue to a line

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

## Give a reviewer access

Run these commands from backend with the same data directory. A reader
can fetch, browse, search, file issues, comment and start line discussions.
A writer can also push, open pull requests and manage issue links and state.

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
issued tokens, then unset GIT_PLATFORM_TOKEN in the client shell.

Owners can inspect grants, manage teams, decide requests and read the
audit history with the [CLI](cli/README.md#request-and-manage-access).
For automation, issue a repository token from Account. A read token
can fetch code but cannot comment. A write token loses push access if
the user becomes a reader. Neither can change access settings.

## Review and merge a pull request

Open **Review and merge** on the pull request. Writers other than the
author can approve or request changes. Owners can protect a branch in
Settings, require approvals and manual checks, or require a queue.
Protection prevents direct pushes and deletion, including by the owner.
Only an administrator can report a manual check. Check the actual test
result before recording it.

Review both commit IDs before confirming. A merge commit keeps the base
and source as parents, in that order. A squash keeps only the base as
its parent. A new commit on either branch requires fresh approvals and
checks. Closing cancels waiting work. Reopening starts a new review.

An attempt ID means the server received the request. Use it to check the
outcome, including after a lost response. For example, from the checkout
root, inspect attempt 19 for repository 7 with the following command.

```bash
backend/.venv/bin/python cli/gp.py merge show 7 19
```

A verified result matches the recorded commit, tree and parents in Git.
Reachability tells you whether the target still contains that commit in
its history. A later commit may have reverted the change.

### Run the queue

An operator runs the queue explicitly. From backend with the same data
directory as the server, process up to ten waiting attempts in repository 7.

```bash
uv run --locked python manage.py process_merge_queue 7 --limit 10
```

Keep the submitting credential valid until dispatch. Signing out can
block a job queued from that session. If two requests target the same
tip, the first merge changes it. Inspect the new comparison for the
stale request and submit it again after review.

## Publish a repository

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

## Share private work in a public project

Choose **Hybrid** during creation or in **Settings → Access**. Private
remains the default. Existing Private and Public repositories keep their
usual Git behavior. Switching a private project to Hybrid exposes its
ordinary history, including deleted files. Start a fresh project if that
history must stay private.

Open **Spaces** and invite named accounts or a team. Everyone in a space
can read its retained history. To share a single build, create an empty
space for its recipients. To work on code, start from a public branch
and clone the space into a separate directory. Existing public clones
keep their URL and can fetch only public work.

The gateway applies the same rules to `git push` and `gp space push`.
You can pre-approve publication of selected files to a public review
branch. **The complete contents of each published file become readable
before merge.** The original commit stays in the space. Leaving Hybrid
requires sealing the private work and never publishes it.

See the [sharing guide](docs/hybrid-guide.md) and
[gp examples](cli/README.md#share-private-work-in-a-hybrid-project).
Only installations using the [older storage layout](docs/hybrid-guide.md#operator-checklist)
need a separate upgrade to use Hybrid. Check the
[current limits](docs/hybrid-guide.md#current-limits) before switching
a project that accepts pull requests from forks.

## Invite questions and fixes

Members can use **Discussions** on private and public repositories.
To invite signed-in visitors to participate in a public project, the
owner can enable outside contributions in **Settings → Community**.
This is off by default. Visitors can then start discussions, reply and
submit a change from their own direct fork. They receive no push access.
Turning the setting off stops new outside submissions and updates.
Published content stays visible to people who can read the repository.

Use **General** for conversation, **Ideas** for proposals or **Q&A** for
a question with an accepted answer. The question author or a writer can
select an answer. Writers can close a topic or hide a post. Hiding an
accepted answer clears the selection, even if the post is later restored.
Find replies and contributions under **Notifications → Community**.

### Send a change from a fork

1. [Fork the project](#fork-or-rename-a-repository), push your branch
   to the copy, then choose **Propose upstream**. You can also start
   from **Pull requests → Open from a fork** in the original project.
2. Select the upstream base and your source branch. Both can be named
   `main`. Check the project, commit IDs and changed paths.
3. **Inspect the entire history before confirming.** Publishing copies
   the chosen commit and all its ancestors, including deleted files,
   merged history and commit metadata. Anyone who can read the upstream
   project can fetch that history, even after a squash or closure. Your
   fork can remain private.
4. To send another revision, push to the same source branch and select
   **Update from fork** on the PR. Until you confirm again, reviewers
   see the last submitted commit. An update requires fresh approvals
   and checks and makes waiting merge attempts stale.

Fork PRs cannot run upstream workflows. A required runner check blocks
the merge. Review the exact revision locally before deciding how to
proceed. See the [participation and publication rules](docs/community.md)
for limits, API calls and CLI commands.

## Find and follow work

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
to you. A biography is public wherever the profile is visible.

From Account, pin up to 12 public repositories you own or have starred,
including other people's forks. **Your first pin can make your profile
and biography public**, even if you have no public projects or
contributions. Making a repository private removes it from every profile.
Unstarring someone else's project removes it from your pins. To feature
it again, add it back explicitly.

Writers can use Projects to move issues and pull requests through triage,
planned, active and done. Moving a card to done leaves the underlying
issue or pull request open. Close or merge it separately.

## Fork or rename a repository

Fork copies a public repository's branches and tags into a new private
repository in your account. It leaves access grants, issues and pull
requests with the original. Use the clone URL of your copy for origin
and add the original as upstream if you want to fetch later changes.

If a response goes missing, check Repositories for the completed copy.
Open Account to retry or cancel any pending fork. A pack over 64 MiB
cannot be copied. Cancel that reservation to free its name. Cancellation
also works if the original becomes private and disappears from view.

Owners can rename a repository in Settings. The old name stays reserved
permanently, even for the owner. Older Git URLs continue to enforce the
repository's current permissions. To use the new name locally, copy the
current clone URL and run `git remote set-url origin URL` in your checkout.

## Keep a copy on another Git server

Open **Settings → Mirrors** as the repository owner. Choose **Push** to
send this project to another server or **Pull** to bring changes here.
Each link runs in one direction. A Hybrid project can send its public
history only. Private spaces cannot be mirrored.

Choose **Preserve** for an existing destination. A deletion, rewrite or
independent change stops the whole update for review. For **Exact**,
first create a separate, empty destination on the receiving server.
Leave out the initial README and license. Exact can replace history and
delete branches or tags it previously synchronized. Keep the old copy.

Select an operator connection or enter an HTTPS URL if enabled. Review the
branch selection and tags before requesting a preview. The worker contacts
the other server for that preview. Approving it allows future transfers
of all history reachable from those tips. An annotated tag can bring in
commits from outside the selected branches. Issues, pull requests, release
assets and Git LFS payloads stay on their original server.

Use [`gp mirror list ID`](cli/README.md#mirror-a-repository) to check
progress and copy the flags for the reviewed connection. A queued preview or sync needs
an operator to run `uv run --locked python manage.py sync_mirrors ID` from
`backend/`. Schedule that command even for sync after push. Each scan
checks for local changes. See the [mirror guide](docs/mirrors.md) for
connection settings, approval commands and conflict recovery.

## Share a build or a discussion file

Open **Tags** to browse a specific Git tag, even if it has no release.
Open **Releases** to publish notes for a tag and attach build files.
The recorded source identifies the exact tag object and commit. If
someone moves or deletes the tag, existing downloads remain available
and the release shows what changed.

Use **Packages** for a file identified by name and version. Select
a branch or tag, check the pinned source and confirm who can download
the file. For scripts, issue a package token in Account with download
or publish access to that repository. Its issuer must keep the necessary
access. See the [CLI guide](cli/README.md) for examples and retries.

**Making a repository public also publishes its releases, assets and
packages.** Issue and pull request attachments stay visible to members
only. The surrounding text can become public. Attach files to saved
messages so readers can find their context.

Files must be 1 byte to 16 MiB each. A repository can store 4,096 active
files totaling up to 1 GiB. Each member can upload up to 128 MiB of
discussion files per repository. Downloads check the file length and
SHA-256. The CLI saves to a new path on Linux using a hard link. Choose
a filesystem that supports hard links. After a lost upload response,
retry with the original request ID and digest printed by the CLI.

### Withdraw a file

Stop the host and queue. Get the repository ID, **file ID** and SHA-256
from the file details. A package ID identifies a different record.
From the backend directory, with the correct installation selected, run

```bash
uv run --locked python manage.py remove_file REPO_ID FILE_ID --sha256 DIGEST
```

Keep the command's output in a private record outside the installation
and its backups. Withdrawal frees quota and blocks further downloads.
It preserves metadata, the original receipt and reserved asset names
and package versions. It cannot recall existing downloads or guarantee
secure erasure. If a file contained a secret, rotate it.

An old backup can restore the bytes. Before restarting, compare the
restored files with your withdrawal record. Repeat the command for each
matching file. It is safe to repeat with the same identifiers and digest.
Investigate a mismatch before reopening access. Migration 0008 blocks
reversal while distribution data or package credentials exist.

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

Only members can read [run details and logs](docs/runs.md#results).
Output appears after cleanup and final access checks. The host keeps
the first 256 KiB for up to 30 days. Keep secrets out of commands and logs.

After an interruption, stop the worker and run
`uv run --locked python manage.py reconcile_automation 7`. This checks
the recorded execution scope and workspace before cleanup. Investigate
unconfirmed ownership before retrying. Recovery never starts a job.
After a restore, keep scanning and execution stopped and add
`--cancel-waiting` to that command for each affected repository.
Recheck credentials, workflow definitions and requirements before
reenabling the worker. Migration 0009 blocks reversal that would lose
automation history or credentials.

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

1. As operator, prepare the [destination file](docs/integrations.md#selecting-a-destination)
   outside the data directory, web build and backups. Use mode 0600,
   a pinned address, a verified TLS hostname and a separate signing key
   per receiver. Set `GIT_PLATFORM_DESTINATIONS` to its absolute path
   for both the web service and delivery process.
2. As owner, confirm the hostname, audience and events in **Settings →
   Integrations**. Check the first waiting event after a matching change.
   A visibility change or destination rotation requires removing the
   old subscription and confirming a new one.
3. Verify [signatures, timestamp freshness and duplicate IDs](docs/integrations.md#delivering-an-event)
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

## Ask a review agent

Review agents start disabled. To offer a signed-in tool and a direct
API, for example, start the server with
`GIT_PLATFORM_REVIEW_ROUTES=openai-codex,google-api`. The repository
owner then enables the desired choices in **Settings → Integrations**.
The [review guide](docs/review-agents.md#choosing-a-route) lists all six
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

## Verification and recovery

See [performance measurements](docs/performance.md) for reproducible CLI,
Git and HTTP benchmarks on two installation sizes.

The browser tests require Chromium for the locked Playwright version. After
setup, run `(cd frontend && bun run playwright install chromium)` if the
browser is missing.

Run `./scripts/check.sh` at the checkout root to check the clients, server
and migrations. The integrated test creates its own users, data directory
and loopback port. It pushes real Git changes, reviews them in Chromium
and the CLI, drops a comment response, revokes access and tests a restore.
The mirror checks use OpenSSL to create a disposable TLS certificate
and transfer Git history in both directions over loopback. To run those
checks separately, use
`backend/.venv/bin/python -B tests/mirrors.py --tls --browser`.
Run `backend/.venv/bin/python -B tests/acceptance.py --large-fork` to
exercise the fork size limit, restart and cancellation. With a full Git
history, `./scripts/check-restore.sh` also opens offline backups with
the review, identity, discovery, merge, distribution, workflow,
integration, review agent, developer tooling and personal discovery versions
of the server.
Add `--browser` to check the current web build against the previous
servers, including filtered links, profiles without pin support and an
ordinary PR on a host without Discussions.
The restore checks also cover a host without Hybrid support, an old
public clone and a private push that updates a public review. They upgrade
a populated host without mirror support and check that restored mirrors
stay paused. Run
`backend/.venv/bin/python -B tests/spaces.py --large-history` separately
to check incremental pushes after 69 MiB of private history.
The discovery check also runs old and new clients against each other’s
servers. On Linux, run `backend/.venv/bin/python -B tests/distribution.py --load`
to time four simultaneous 16 MiB uploads and a discussion comment and
measure peak server memory.
Run `backend/.venv/bin/python -B tests/receive.py --personal` separately on Linux
to check a long protected history, a large pack and a forced restart
during a push. It also checks recovery after Git updates a branch and
the host stops before recording the change. The test terminates its own
disposable host and Git writer.
Run `backend/.venv/bin/python -B tests/https_origin.py --tooling` separately
with Nginx and OpenSSL installed. It checks HTTPS on loopback, including
a named account that clones and pushes through the proxy.
On a configured Linux worker, run
`backend/.venv/bin/python -B tests/acceptance.py --automation --runner --browser`
to exercise real isolated jobs and merge checks against a disposable host.

Stop the server with Ctrl+C or SIGTERM and wait for a clean exit before
backing up, upgrading or restoring. Stop workflow scans, execution,
delivery timers, active delivery workers, mirror timers, mirror workers
and merge processing too.
Allow up to 75 seconds for in-flight Git work.
After a forced stop, check for remaining Git processes and verify the
repository state before taking a backup. Copy the complete private
data directory, including hidden files, database, keys and bare repositories.
SQLite uses write-ahead logging. Keep the database on local storage and
include any remaining `-wal` and `-shm` files in the offline copy.
Restore to a fresh private directory and set GIT_PLATFORM_DATA to that path.
Keep the server offline. A backup can bring back revoked tokens, previous
passwords and grants. Reconcile visibility, grants, teams and requests before
reopening the installation. Use the pre-upgrade backup for a rollback.

On installations with Hybrid enabled, preserve the entire directory,
including the reserved `platform.sqlite3` directory, `format-2`, `hybrid`
and `spaces`. From `backend/`, run `uv run --locked python manage.py disarm_spaces`
offline after restoring. Follow the [operator checklist](docs/hybrid-guide.md#operator-checklist)
to reconcile each affected repository before reopening access.

After restoring a host with mirrors, run
`uv run --locked python manage.py disarm_mirrors` offline from `backend/`.
Keep the operator file and credential directory outside the backup. Verify
the current credentials and both repositories before approving a fresh
preview. A local restore cannot undo a push to another server. Migration
0015 protects retained mirror history and receipts against rollback.

On versions with integrations, keep delivery disabled after restore.
From `backend/`, run `uv run --locked python manage.py disarm_deliveries`
before starting any timer. This retires restored subscriptions across
all repositories. If a worker holds a lock, stop it and repeat the
command. Check uncertain deliveries with each receiver, review held
contributions and have owners subscribe again. Migration 0010 refuses
reversal while integration history exists.

Migration 0011 protects shared advice, repository policy and retry
receipts. Even saving an unchanged policy creates a receipt. Once any
of these records exist, rolling back requires the pre-upgrade backup.
Leave `GIT_PLATFORM_REVIEW_ROUTES` unset while checking a restored copy.
Members can read earlier advice with all routes disabled.

Migration 0012 stops if a merge is still publishing or requires recovery.
Use the previous release to [reconcile each affected repository](#recover-an-interrupted-merge)
with writers stopped, then retry the upgrade. Restore the pre-upgrade
backup for rollback if reversing the migration would lose pins, retry
receipts or change history.

Migration 0007 reserves `refs/git-platform` for merge evidence. If the
preflight reports a collision, preserve the old repository and inspect
the conflicting refs offline before retrying. Reversal is blocked once
review, policy or merge history would be lost.
Migration 0005 refuses reversal while scoped tokens exist because an
older server would treat them as unrestricted account credentials.
Migration 0006 protects aliases, pending and completed forks and authored
discovery data. After restoring a backup, verify that old remote names
still identify the intended repositories before accepting pushes.
For each affected account, run `uv run --locked python manage.py revoke_token USER`
and `uv run --locked python manage.py changepassword USER` from backend.
The password change also invalidates restored browser sessions. Replace
any restored recovery codes with `uv run --locked python manage.py issue_recovery USER`
on versions that support them. If you
cannot identify affected accounts, rotate credentials for all of them.
Verify refs, comments and grants before reopening access or retiring
the previous copy.

### Recover a fork submission

Before upgrading, check for existing refs under
`refs/git-platform/proposals`. Migration 0013 refuses collisions. Preserve
the affected repositories and investigate the refs before retrying.
Use the pre-upgrade backup if rolling back would discard contributions
or receipts.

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
[filename limits](docs/personal-discovery.md#language-coverage-when-a-scan-stops)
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
running. Preserve a complete copy of the installation. From backend run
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

See the [HTTP contract and size limits](docs/contract.md),
[collaboration API](docs/collaboration.md), [access rules](docs/identity.md),
[discovery and forks](docs/discovery.md), [filters, pins and Feed](docs/personal-discovery.md),
[review and merge](docs/landing.md),
[research gaps](docs/research-gaps.md),
[frontend design](docs/frontend.md) and [GitHub research](docs/github-research/README.md).
