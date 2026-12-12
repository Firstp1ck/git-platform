# Git Platform

Host Git repositories on one Linux machine. Sign in to create a private
repository, push a branch and review it in the browser or terminal.
Owners can grant access to people and teams or publish a repository for
anyone who can reach the installation. Merge changes with Git.

The server listens on 127.0.0.1. Keep plain HTTP local. For remote access,
follow the [HTTPS proxy checklist](docs/identity.md#operator-checklist)
and configure the same HTTPS origin in the server and CLI.

## Install and start

Use Bash, Git with git-http-backend, uv, Python 3.13, Bun and Node. The
[architecture guide](docs/architecture.md) explains the storage model.
Choose a private data directory outside the checkout. Setup creates it with
mode 0700 if it does not exist. Use the same setting for every server and
administration command.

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

From a local repository with a main branch, push directly to the URL shown
on the Code page. Include a branch with at least one change relative to main.

```bash
git push http://127.0.0.1:8000/git/alice/relay.git main fix/http
```

Refresh Code, choose the branch and open **New pull request**. Select
fix/http as the source and main as the target. Review the files, then use
Discussion to leave a comment. If either tip moves, refresh the comparison
and review the new changes before posting.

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

## Publish a repository

Publishing makes all reachable branches and their history, issues and
reviews readable without signing in. Review that content first. To publish
alice/relay, replace 7 with its ID and confirm its full name.

```bash
backend/.venv/bin/python cli/gp.py repo show 7
backend/.venv/bin/python cli/gp.py repo visibility 7 public --confirm alice/relay
backend/.venv/bin/python cli/gp.py --anonymous explore
```

Signed-in visitors can request reader access. Making the repository
private again stops future guest reads. Existing clones remain with
their recipients.

## Verification and recovery

The browser tests require Chromium for the locked Playwright version. After
setup, run `(cd frontend && bun run playwright install chromium)` if the
browser is missing.

Run `./scripts/check.sh` at the checkout root to check the clients, server
and migrations. The integrated test creates its own users, data directory
and loopback port. It pushes real Git changes, reviews them in Chromium
and the CLI, drops a comment response, revokes access and tests a restore.
Run `backend/.venv/bin/python -B tests/https_origin.py` separately with
Nginx and OpenSSL installed to test HTTPS on loopback.

Stop the server with Ctrl+C or SIGTERM and wait for a clean exit before
backing up or restoring. Allow up to 75 seconds for in-flight Git work.
After a forced stop, check for remaining Git processes and verify the
repository state before taking a backup. Copy the complete private
data directory, including hidden files, database, keys and bare repositories.
Restore to a fresh private directory and set GIT_PLATFORM_DATA to that path.
Keep the server offline. A backup can bring back revoked tokens, previous
passwords and grants. Reconcile visibility, grants, teams and requests before
reopening the installation. Use the pre-upgrade backup for a rollback.
Migration 0005 refuses reversal while scoped tokens exist because an
older server would treat them as unrestricted account credentials.
For each affected account, run `uv run --locked python manage.py revoke_token USER`
and `uv run --locked python manage.py changepassword USER` from backend.
The password change also invalidates restored browser sessions. Replace
any restored recovery codes with `uv run --locked python manage.py issue_recovery USER`
on versions that support them. If you
cannot identify affected accounts, rotate credentials for all of them.
Verify refs, comments and grants before reopening access or retiring
the previous copy.

See the [HTTP contract and size limits](docs/contract.md),
[collaboration API](docs/collaboration.md), [access rules](docs/identity.md),
[research gaps](docs/research-gaps.md),
[frontend design](docs/frontend.md) and [GitHub research](docs/github-research/README.md).
