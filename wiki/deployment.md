# Deploy Git Platform on Linux

Choose [Docker Compose](#docker-compose) for a self-hosted server or
[native systemd](#native-systemd) to manage the web process and repository
jobs as user services. Both run one web server on one Linux machine.
Use native Linux if you plan to execute repository workflows.

## Before you start

Use Bash in the checkout root as a dedicated, unprivileged account.
Keep the checkout available after installation. Choose a new directory
for Git Platform's accounts, repositories and uploads. Use local storage
outside the checkout and any web root. Use a canonical absolute path with no
spaces or symlinks.

The default port is `8000`.
To change it, export `GIT_PLATFORM_PORT` with a value from 1024 to 65535
before running these commands. Run them once for either method.

```bash
export GIT_PLATFORM_DATA="$HOME/.local/share/git-platform"
./deploy/configure
```

[Configure](../deploy/configure) creates the directory with mode `0700`
and writes the account's numeric UID and GID, absolute data path and port
to a private, ignored `.env` in the checkout root. If either the directory
or `.env` already exists, the script stops without replacing it.
Keep this shell open for the rest of setup. If you later
[switch between Compose and systemd](#upgrade-or-switch-deployments),
keep the same configuration.

Use plain `NAME=value` lines in `.env`, with literal absolute paths.
Keep shell variables consistent with that file. Compose gives exported
values precedence. For remote use, set `GIT_PLATFORM_HTTPS_ORIGIN` in
`.env` and follow the [TLS proxy checklist](identity.md#operator-checklist).
Leave this setting absent for loopback HTTP. Never put passwords or tokens
in the checkout.

## Docker Compose

Use [Docker Engine 25 or later](https://docs.docker.com/reference/dockerfile/#healthcheck)
on Linux with Docker Compose v2.20.2 or later, a local daemon
and standard host UID mapping. The [image](../Dockerfile) builds the web
client and locked Python environment from source. The [service](../compose.yaml)
uses [Linux host networking](https://docs.docker.com/engine/network/drivers/host/)
so the existing listener stays on `127.0.0.1`. The container shares the host's network namespace. Use a
trusted host and keep the reverse proxy on that machine.

```bash
docker compose config --quiet
docker compose build web
docker compose run --rm -T web migrate --noinput
read -rsp 'New password for alice: ' password
echo
printf '%s\n' "$password" | docker compose run --rm -T web create_user alice --password-stdin
unset password
docker compose up -d --no-build --wait --wait-timeout 60
docker compose ps
```

If Compose lacks its build plugin, use
`docker build -t "$(docker compose config --images)" .` for this single
service in place of `docker compose build web`. Stop at any failed step.
The example creates `alice` once. Use your own username if you prefer.

Check for **healthy** and [sign in](#verify-the-installation).
The health check requests the built website using the configured Host
header. For startup errors, run `docker compose logs --tail=50 web`.
Use `docker compose down` to stop the service. The database, keys,
repositories and uploads stay in the host directory mounted at `/data`.
Use the same `up` command to restart or apply changes to `.env`.

For administration while running, replace `uv run --locked python manage.py`
in the [operator guide](../TECHNICAL.md) with
`docker compose exec -T web sh ../deploy/run`. For offline operations
use `docker compose run --rm -T web` with the server stopped.

### Optional integrations in Compose

To enable shared themes, repository mirrors or webhooks, copy
[the example overlay](../deploy/compose.integrations.yaml) to
`compose.override.yaml` in the checkout root. Keep only the settings and
mounts you need. Set the corresponding host directories in `.env`.

| Variable | Contents |
| --- | --- |
| `GIT_PLATFORM_CONFIG_DIR` | A dedicated read-only mount containing [themes.json](appearance.md#publish-a-shared-theme), [mirrors.json](mirrors.md#network-and-configuration) and [destinations.json](integrations.md#selecting-a-destination). Each file must be owned by the service account with mode `0600`. |
| `GIT_PLATFORM_VAULT_DIR` | A separate writable directory with mode `0700` for owner-supplied mirror credentials. Mounting this enables custom connections. |

Keep both directories outside the checkout and the data backup. Recreate
the service with the same `up` command. For periodic jobs, schedule the
following commands on the host from this checkout. Replace `7` with a
repository ID and choose only the jobs you want. Prevent overlapping runs.

```bash
docker compose exec -T web sh ../deploy/run job merge-7
docker compose exec -T web sh ../deploy/run job mirror-7
docker compose exec -T web sh ../deploy/run job scan-7
docker compose exec -T -e GIT_PLATFORM_DELIVERY=1 web sh ../deploy/run job delivery-7
```

A mirror scan can contact another server and transfer Git history.
Delivery can send events to configured destinations. Workflow scans
can queue jobs. The image has no workflow execution sandbox.

## Native systemd

Use a dedicated Linux user with a running systemd user manager and the
[checkout prerequisites](../DEVELOPMENT.md#set-up-a-checkout). The units
expect the checkout at `~/git-platform`. If you keep it elsewhere and
that name is free, run `ln -sT "$PWD" "$HOME/git-platform"` once.

After [configuration](#before-you-start), use the same shell and data path.

```bash
./scripts/setup.sh
read -rsp 'New password for alice: ' password
echo
printf '%s\n' "$password" | (cd backend && sh ../deploy/run create_user alice --password-stdin)
unset password
install -d "$HOME/.config/systemd/user"
install -m 0644 deploy/systemd/* "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now git-platform.service
systemctl --user status git-platform.service
```

For unattended startup at boot and after logout, have the host administrator
enable lingering for this account with `loginctl enable-linger USERNAME`.
Check logs with `journalctl --user -u git-platform.service -n 50`.
After changing `.env`, run `systemctl --user restart git-platform.service`.
Use `systemctl --user stop git-platform.service` to stop the host.
For manual administration, export the same data path and applicable settings
from `.env` in your shell before using the operator commands.

### Repository timers

No timer starts with the website. Enable one instance for each job and
repository. For example, to process the merge queue in repository 7, run

```bash
systemctl --user enable --now git-platform-job@merge-7.timer
systemctl --user list-timers 'git-platform-job@*'
journalctl --user -u git-platform-job@merge-7.service -n 30
```

The first run is due after 30 seconds. The next run is due one minute
after the previous run finishes. The worker also supports a manual start
with `systemctl --user start git-platform-job@merge-7.service`.

| Instance | What it does |
| --- | --- |
| `merge-7` | [Process queued merges](../TECHNICAL.md#run-the-queue) |
| `mirror-7` | [Check due mirrors](../TECHNICAL.md#run-a-mirror), including manual requests |
| `scan-7` | Observe branch, pull request and schedule changes |
| `delivery-7` | [Send queued events](../TECHNICAL.md#send-events-to-an-approved-receiver). Requires `GIT_PLATFORM_DELIVERY=1` in `~/.config/git-platform/delivery-7.env`. |
| `runner-7` | Execute one waiting job. Check the [sandbox requirements](../TECHNICAL.md#run-checks-on-a-branch-or-pull-request) first. Requires `GIT_PLATFORM_RUNNER=1` in `~/.config/git-platform/runner-7.env`. |

Use private files for worker settings. Set shared integration paths
in the checkout's `.env` so both the server and workers see them.
Keep execution and delivery switches in the relevant instance file.
To retire a timer, use `systemctl --user disable --now git-platform-job@merge-7.timer`.
Let any running job finish.

## Verify the installation

Open [Git Platform](http://127.0.0.1:8000) or your configured address,
sign in and [create a private repository](../README.md#create-a-repository).
Push a branch and verify it appears under **Code**. Restart the service,
sign in again and confirm the branch tip still matches `git rev-parse HEAD`.

If the host reports a missing database or installation key, stop and
check the path, mount and account. Restore the complete backup if needed.
Creating another key changes how the host recognizes approved integrations.

## Upgrade or switch deployments

Use these steps when you switch between Compose and systemd or install a
future update. Keep the same service account and data directory. Never
run both deployments against the same installation. Before switching,
disable automatic startup of the service you're replacing and retire its
schedules.

1. Pause external schedules. On native Linux, record enabled timers and
   stop them with `systemctl --user stop 'git-platform-job@*.timer'`.
   Wait for active workers to finish. Stop the web service or run
   `docker compose down`. For native upgrades spanning a reboot, disable
   automatic startup until verification is complete.
2. Take and verify a [complete offline backup](../TECHNICAL.md#back-up-the-installation).
   Keep the matching code, private `.env`, local overrides and worker
   settings. Store the external integration files separately.
3. Prepare the checkout. Preserve `.env` and the original absolute
   data path. If you ran the server in the foreground without `.env`, set
   `GIT_PLATFORM_DATA`, `GIT_PLATFORM_USER` (numeric UID:GID) and
   `GIT_PLATFORM_PORT` by hand. Check [upgrade prerequisites](../TECHNICAL.md#upgrade-an-existing-host).
   Skip fresh configuration and account creation.
4. For Compose, rebuild the image and run the offline `migrate` command
   above. For native Linux, export the original `GIT_PLATFORM_DATA`, run
   the following commands from the new checkout and verify that
   `~/git-platform` points to it.

   ```bash
   (cd frontend && bun install --frozen-lockfile && bun run build)
   (cd backend && uv sync --locked --python 3.13 && sh ../deploy/run migrate --noinput)
   install -m 0644 deploy/systemd/* "$HOME/.config/systemd/user/"
   systemctl --user daemon-reload
   ```

5. Start only the new web service. Verify access and Git tips before
   resuming the recorded timers or external schedules.

For rollback, stop everything and use the matching release with its
[offline restore procedure](../TECHNICAL.md#restore-an-offline-copy).
Keep the host offline while disarming restored integrations and private
spaces. Restoring a backup cannot undo a remote push or event delivery.
