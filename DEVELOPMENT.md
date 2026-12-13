# Developing Git Platform

[First use](README.md) · [Operating a host](TECHNICAL.md) · [Architecture](wiki/architecture.md)

The website and the `gp` command both use the versioned HTTP API. When
changing a workflow, check what both clients send, what Git records and
what a retry will do if the response goes missing.

## Try the website locally

Run `./start.sh` from the checkout root as a regular Linux user. It uses
the tools listed below plus `rsync`, `flock`, `timeout` and bubblewrap
with unprivileged user namespaces. Open <http://127.0.0.1:8000/>
and sign in with username `demo` and password `demo`. For another port,
run `./start.sh 8080`. Ctrl+C stops the site and its workers.

**Use a trusted machine and disposable content and credentials.** Anyone
on the machine can use the demo login. The launcher processes queued
merges, scans workflows, runs jobs, checks mirrors and delivers subscribed
events while it is open. Restarting resumes pending work. A mirror preview
can contact a real remote before you approve a transfer. Workflow execution
needs the [Linux runner prerequisites](TECHNICAL.md#run-checks-on-a-branch-or-pull-request),
including a systemd user session and cgroup v2. Jobs fail if isolation fails.

Git ignores `demo/`. The launcher rebuilds `demo/app/` and keeps SQLite,
repositories and the installation key in `demo/data/`. The site's home,
caches and temporary files stay in `demo/home/` and `demo/tmp/`.
To add a second test account after setup, run this from the checkout root.

```bash
printf '%s\n' 'test-only' | GIT_PLATFORM_DATA="$PWD/demo/data" \
  demo/app/backend/.venv/bin/python -B demo/app/backend/manage.py create_user bob --password-stdin
```

The launcher creates three files in `demo/config/` and preserves edits
across restarts. Keep them private to your account (mode `0600`).

- Under **Settings → Mirrors**, enter an HTTPS URL or add an
  [operator remote](wiki/mirrors.md#network-and-configuration) to `mirrors.json`.
  Owner credentials live in `demo/vault/`. Bubblewrap gives the web server
  and mirror worker a private mount for this directory outside the Git tree.
- Add [extension destinations](wiki/integrations.md#selecting-a-destination)
  to `destinations.json`, then subscribe in repository settings. Both
  external service lists start empty.
- In **Account → Appearance**, try Harbor as the dark palette. Edit
  `themes.json` to [publish shared themes](wiki/appearance.md#publish-a-shared-theme).

To test [private artifacts](wiki/runs.md#private-workflow-artifacts), add
the example step to a workflow in **Settings → Automation**. Dispatch it
from **Runs** and open the successful attempt to verify the download.
The demo stores the bytes in `demo/data/artifacts/` and tracks expiry
in SQLite. Start with `DEMO_ARTIFACT_DAYS=1 DEMO_ARTIFACT_BYTES=1048576 ./start.sh`
to test a one-day lifetime and a 1 MiB quota per repository.

Owners can enable any [review route](wiki/review-agents.md#choosing-a-route).
Running a review still requires a configured provider on the reviewer's machine.
To test the launcher in a disposable checkout with a local HTTPS peer,
run `python3 -B tests/demo.py` with OpenSSL and the runner prerequisites.

## Set up a checkout

Use Linux, Bash, Git with `git-http-backend`, uv, Python 3.13, Bun and
Node.js. The [web manifest](frontend/package.json) specifies Bun 1.4.5.
The [backend manifest](backend/pyproject.toml) requires Python 3.13.
Merge verification has been tested with Git 2.56.1.

Keep the executable bit on [the branch protection hook](backend/hosting/receive_hooks/update).
It protects an exact branch name even when the branch is absent. The
server disables repository-supplied hooks.

**Setup runs migrations.** For development, choose a new absolute path
outside the checkout on a local filesystem. Never point tests or a second
checkout at a live installation. To test migrations, work on an
[offline copy](TECHNICAL.md#restore-an-offline-copy).

Start at the checkout root in Bash. The example uses the default data
path. If it's already in use, choose a different path and keep it set
for every command.

```bash
export GIT_PLATFORM_DATA="$HOME/.local/share/git-platform"
./scripts/setup.sh
```

[Setup](scripts/setup.sh) installs the locked web dependencies, builds
the website, creates or updates the locked Python environment and runs
the migrations. Keep the same
`GIT_PLATFORM_DATA` in this shell. Follow
[Create the first account and start the host](TECHNICAL.md#create-the-first-account-and-start-the-host)
to sign in. For later web changes, rebuild with
`(cd frontend && bun run build)` from the checkout root.

## Where a change belongs

| If you change | Start here |
| --- | --- |
| HTTP routes, permissions or errors | [Routes](backend/hosting/urls.py), [request handling](backend/hosting/api.py), [HTTP contract and limits](wiki/contract.md) and [access decisions](wiki/identity.md) |
| Storage, migrations or operator commands | [Models](backend/hosting/models.py), [migrations](backend/hosting/migrations), [management commands](backend/hosting/management/commands) and [installation layout](backend/hosting/layout.py) |
| A Git read, push or merge | [Git adapter](backend/hosting/git.py), [Smart HTTP](backend/hosting/transport.py), [writer locks and publication](backend/hosting/publication.py) and [merge rules](wiki/landing.md) |
| Browser navigation or forms | [Web client](frontend/src), [design guide](wiki/frontend.md) and [browser and unit tests](frontend/tests) |
| A terminal command | [Command dispatcher](cli/gp.py), [CLI tests](cli/tests), [tooling contract](wiki/tooling.md) and [CLI guide](cli/README.md) |
| Behavior shared by clients | [Wire examples](wiki/fixtures), [backend tests](backend/hosting/tests) and [cross-client scenarios](tests) |

Django serves the built React client and API on the same origin.
SQLite holds account and review records. Git owns objects and refs.
An interrupted Git write can leave work for a later process to reconcile.
Keep the durable decision and the exact revision together. A later branch
tip cannot stand in for the revision the user approved.

## Read a list from a script

The public [API catalog](wiki/tooling.md#api-access-from-scripts) at
`GET /api/v1/schema` lists operations, permissions, accepted fields and
paging rules. With an ordinary bearer token, `GET /api/v1/account/identity`
returns the username, scope and repository ID when restricted to one repository.

For example, `GET /api/v1/repos?fields=id,name&limit=10` returns up to ten
memberships, newest ID first. If `next` is 27, add `&before=27` to the next
request. Stop when `next` is null. Issues and pull requests use their local
numbers as cursors. A cursor still works when you omit the number from
the selected fields. Each page checks access again.

For a write with a receipt, preserve the request ID and original inputs
when retrying. Check the current state separately. A replay can acknowledge
an earlier action even if someone has since changed the result.

## Workflow contracts

- [Collaboration](wiki/collaboration.md), [discussions and fork proposals](wiki/community.md), [discovery and forks](wiki/discovery.md) and [filters, pins and Feed](wiki/personal-discovery.md)
- [Private spaces](wiki/private-spaces.md), [space API](wiki/space-api.md) and [repository mirrors](wiki/mirrors.md)
- [File distribution](wiki/distribution.md), [automation](wiki/automation.md), [run results](wiki/runs.md), [events and declared contributions](wiki/integrations.md) and [review agents](wiki/review-agents.md)
- [GitHub research](wiki/github-research/README.md) and [research gaps](wiki/research-gaps.md)

## Verification

Run commands here from the checkout root after setup. The browser tests
need Chromium for the locked Playwright version. If it is missing, run
`(cd frontend && bun run playwright install chromium)`. Mirror tests use
OpenSSL to issue a disposable certificate.

```bash
./scripts/check.sh
```

[The check script](scripts/check.sh) uses a temporary data directory.
It checks web types, unit tests, a production build, Chromium workflows,
migration drift, Django tests, CLI tests and live cross-client scenarios.
The scenarios create users, push real Git changes, review them, drop a
comment response, revoke access and exercise recovery on loopback.

With the full Git history available, run
`./scripts/check-restore.sh --browser`. [The restore script](scripts/check-restore.sh)
extracts development snapshots from Git without changing branches.
It tests migrations with populated databases and runs clients against
servers with different features. It also checks that a public clone
created before enabling Hybrid still sees only public work and that
restored mirrors stay paused. Omit `--browser` to skip the web checks.

### Deployment checks

Run these as an unprivileged user after building the website. The smoke
test creates disposable data, pushes to a private repository, checks worker
dispatch and verifies the same commit after restarting on native Linux.
The optional image test starts the first server through Compose and
reopens its data with the native service command. The test removes its
temporary containers. It leaves the local image available for reuse.

```bash
backend/.venv/bin/python -B tests/deployment.py
systemd-analyze --user verify deploy/systemd/*
docker build -t git-platform:smoke .
backend/.venv/bin/python -B tests/deployment.py --compose-image git-platform:smoke
```

The systemd check needs a user manager. To check scheduling, use a
disposable account with the [native deployment](wiki/deployment.md#native-systemd).
Enable the merge timer for a test repository, check the journal for a
completed attempt scan, then disable the timer and stop the service.

### Focused and optional checks

Use the built website for browser scenarios. The large and host-specific
checks below have their own prerequisites. A normal check run can skip
the optional runner sandbox tests.

| Command | What it exercises |
| --- | --- |
| `backend/.venv/bin/python -B tests/mirrors.py --tls --browser` | Real Git transfers in both directions against a disposable HTTPS peer, including CLI setup and browser approval |
| `backend/.venv/bin/python -B tests/acceptance.py --large-fork` | Fork size limit, restart and cancellation |
| `backend/.venv/bin/python -B tests/spaces.py --large-history` | Incremental private pushes after 69 MiB of history |
| `backend/.venv/bin/python -B tests/distribution.py --load` | Four simultaneous 16 MiB uploads, one comment and peak memory on Linux |
| `backend/.venv/bin/python -B tests/receive.py --personal` | Protected history, a large pack and recovery after Git advances a branch. This Linux check terminates its own disposable host and writer. |
| `backend/.venv/bin/python -B tests/https_origin.py --tooling` | Git and a named CLI account through a loopback proxy. Requires Nginx and OpenSSL. |
| `backend/.venv/bin/python -B tests/acceptance.py --automation --runner --browser` | Isolated jobs and required merge checks on a [configured Linux worker](TECHNICAL.md#run-checks-on-a-branch-or-pull-request) |

See [performance measurements](wiki/performance.md) for the reproducible
CLI, Git and HTTP workloads and the two installation sizes.

## Upgrade and rollback checks

The migration numbers below identify schema changes during development.
Test them against populated data and verify refused downgrades
leave the installation intact. Use the [offline recovery procedure](TECHNICAL.md#restore-an-offline-copy)
for an actual rollback. The [migrations](backend/hosting/migrations)
guard more than the current rows visible in the UI.

| Migration | What to check |
| --- | --- |
| 0005 and 0006 | Code without token scopes would treat scoped tokens as unrestricted credentials. Preserve aliases, pending and completed forks and authored discovery data. |
| 0007 | Check for collisions with the reserved `refs/git-platform` namespace before adding merge evidence. Preserve reviews, branch policies and attempts. |
| 0008 to 0010 | Check retained files and package credentials, workflow history and credentials, delivery records and contribution receipts before reversal. |
| 0011 | Policy changes, shared advice and even receipts for unchanged policy settings can prevent rollback. |
| 0012 | Resolve in-flight merge publications with the build that started them. Check pins, receipts and whether backfill would change recorded activity. |
| 0013 | Check `refs/git-platform/proposals` for existing refs. Protect submitted revisions, contributions and receipts. |
| 0014 | Test initial setup and conversion from a development database. Check that a build without Hybrid support cannot open the converted installation. |
| 0015 | Preserve mirror history and receipts, including after removal. Check that restored mirrors require approval again. |
| 0017 | A retained workflow declaration or artifact record blocks reversal. Restore the matching offline backup, including the artifacts directory. |

### Convert a development database

Use this procedure only if a development build stored its database in a
**file** at `$GIT_PLATFORM_DATA/platform.sqlite3` and you need Hybrid.
Standard setup reserves that path as a **directory**. Leave it in place.

1. Stop the server, scans, workers and timers. Take a
   [complete offline backup](TECHNICAL.md#back-up-the-installation).
   Verify that the build that created the database can open the backup
   in a separate offline location.
2. With the current checkout and the same private data directory, run
   `uv run --locked python manage.py migrate --noinput` from `backend/`.
   Then run `uv run --locked python manage.py enable_hybrid` offline.

Conversion preserves repository modes and blocks builds without Hybrid
support from opening the installation. Rollback requires the offline
backup and its matching build.
