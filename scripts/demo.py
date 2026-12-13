"""Supervise the local demo's web server and bounded repository commands."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import django
from django.core.management import call_command
from django.db import DatabaseError, connections
from django.db.models import Q
from django.utils import timezone
from hosting.review_routes import ROUTES

ROOT = Path(__file__).resolve().parents[2]
MANAGE = [sys.executable, "manage.py"]
POLL_SECONDS = 3
VAULT = "/dev/git-platform-vault"
USER_MANAGER = Path(f"/run/user/{os.getuid()}/systemd/private")
# Allow eight 120-second mirror operations and the runner's 180-second budget.
LIMITS = {
    "sync_mirrors": 1000,
    "process_merge_queue": 600,
    "scan_workflows": 120,
    "deliver_events": 90,
    "process_automation": 210,
}
FLAGS = {
    "deliver_events": "GIT_PLATFORM_DELIVERY",
    "process_automation": "GIT_PLATFORM_RUNNER",
}


def isolated(command, *, vault=False):
    # Git starts its own sessions. A PID namespace also stops those descendants
    # if a command is interrupted while it holds a repository lock.
    args = [
        "bwrap",
        "--die-with-parent",
        "--unshare-pid",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind",
        str(ROOT),
        str(ROOT),
    ]
    if vault:
        # /dev is private to this namespace, outside any checkout.
        args.extend(
            [
                "--bind",
                str(ROOT / "vault"),
                VAULT,
                "--setenv",
                "GIT_PLATFORM_MIRROR_VAULT",
                VAULT,
            ]
        )
    return [*args, "--", *command]


def runner_command(args):
    # A console or SSH login can be in a logind session scope. The sandbox
    # verifies job scopes under the runner's own user-manager slice.
    if not USER_MANAGER.exists():
        return args
    group = Path("/proc/self/cgroup").read_text()
    if f"/user@{os.getuid()}.service/" in group:
        return args
    return [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--no-ask-password",
        "--expand-environment=no",
        *args,
    ]


def configure():
    from hosting import appearance, destinations
    from hosting.mirrors import connections as mirrors

    defaults = {
        "mirrors.json": {"remotes": []},
        "destinations.json": {"destinations": []},
        "themes.json": {
            "light": "builtin:stock",
            "dark": "builtin:stock",
            "themes": [
                {
                    "id": "shared:harbor",
                    "palette": {
                        "version": 1,
                        "name": "Harbor",
                        "appearance": "dark",
                        "canvas": "#101E28",
                        "accent": "#88C0D0",
                    },
                }
            ],
        },
    }
    for name, document in defaults.items():
        with suppress(FileExistsError), (ROOT / "config" / name).open("x") as stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
    if not Path(VAULT).samefile(ROOT / "vault") or not mirrors.enabled():
        raise SystemExit(
            "The demo mirror vault is unavailable. Check demo/vault ownership and mode."
        )
    for name, state in (
        ("mirrors", mirrors.configuration()[0]),
        ("destinations", destinations.configuration()[0]),
        ("themes", appearance.catalog()[0]["configuration"]),
    ):
        if state != "ready":
            print(
                f"Check demo/config/{name}.json and its permissions (0600).",
                file=sys.stderr,
            )


def work(scan_due):
    """Select candidate repositories. Commands still check current state and permissions."""
    from hosting.mirrors.worker import BUSY, QUEUED
    from hosting.models import UNFINISHED, Delivery, MergeAttempt, Mirror, Run, Workflow

    now = timezone.now()
    mirrors = Mirror.objects.filter(
        Q(state__in=BUSY + QUEUED)
        | Q(state="active", on_push=True)
        | Q(state="active", next_at__lte=now)
    )
    deliveries = Delivery.objects.filter(
        Q(status="sending") | Q(status="waiting", next_at__lte=now)
    )
    merges = MergeAttempt.objects.filter(status__in=("publishing", "waiting"))
    return {
        "sync_mirrors": mirrors.values_list("repo_id", flat=True),
        "process_merge_queue": merges.values_list("pull__repo_id", flat=True),
        "scan_workflows": Workflow.objects.filter(enabled=True).values_list("repo_id", flat=True)
        if scan_due
        else (),
        "deliver_events": deliveries.values_list("hook__repo_id", flat=True),
        "process_automation": Run.objects.filter(
            Q(status__in=UNFINISHED)
            | Q(runartifact__purged=False, runartifact__expires_at__lte=now)
        ).values_list("repo_id", flat=True),
    }


def stop(process):
    if process.poll() is not None:
        return
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def launch(command, repo):
    from hosting.models import EXECUTING, Run

    if (
        command == "process_automation"
        and Run.objects.filter(repo_id=repo, status__in=EXECUTING).exists()
    ):
        command = "reconcile_automation"
    args = [*MANAGE, command, str(repo)]
    if command in ("process_automation", "reconcile_automation"):
        args = runner_command(args)
    else:
        args = isolated(args, vault=command == "sync_mirrors")
    env = os.environ.copy()
    if command in FLAGS:
        env[FLAGS[command]] = "1"
    return subprocess.Popen(args, env=env, start_new_session=True)


def supervise(port):
    stopping = False

    def shutdown(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    children = {}
    previous = {}
    next_scan = 0
    web = subprocess.Popen(
        isolated([sys.executable, "-u", "demo.py", "web"], vault=True), start_new_session=True
    )
    try:
        deadline = time.monotonic() + 20
        while not stopping and web.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SystemExit("Demo server startup timed out.")
                time.sleep(0.1)
        if web.poll() is not None:
            raise SystemExit(web.returncode or 1)
        if stopping:
            return
        print(f"Open http://127.0.0.1:{port}/   Initial login is demo / demo. Stop with Ctrl+C.")
        while not stopping:
            if web.poll() is not None:
                raise SystemExit(web.returncode or 1)
            for command, candidates in work(time.monotonic() >= next_scan).items():
                if stopping:
                    break
                if command in children:
                    child, deadline = children[command]
                    if child.poll() is None:
                        if time.monotonic() < deadline:
                            continue
                        stop(child)
                    if child.returncode:
                        print(
                            f"{command} {previous[command]} failed. Check the output above.",
                            file=sys.stderr,
                        )
                    del children[command]
                try:
                    repos = sorted(set(candidates))
                    if not repos:
                        continue
                    # Rotate even when a repository needs operator intervention.
                    repo = next((r for r in repos if r > previous.get(command, 0)), repos[0])
                    child = launch(command, repo)
                except DatabaseError:
                    print(f"Could not check {command}. Retrying shortly.", file=sys.stderr)
                    continue
                previous[command] = repo
                if command == "scan_workflows":
                    next_scan = time.monotonic() + 15
                children[command] = child, time.monotonic() + LIMITS[command]
            try:
                web.wait(timeout=POLL_SECONDS)
            except subprocess.TimeoutExpired:
                pass
    finally:
        stop(web)
        for child, _ in children.values():
            stop(child)
        if "process_automation" in children and children["process_automation"][0].returncode:
            subprocess.run(
                runner_command(
                    [*MANAGE, "reconcile_automation", str(previous["process_automation"])]
                ),
                timeout=30,
                check=True,
            )
        connections.close_all()


def main():
    os.umask(0o077)
    if ROOT.name != "demo" or os.environ.get("GIT_PLATFORM_DATA") != str(ROOT / "data"):
        raise SystemExit("Run ./start.sh from the checkout.")
    for key in ("MIRRORS", "DESTINATIONS", "THEMES"):
        os.environ["GIT_PLATFORM_" + key] = str(ROOT / "config" / f"{key.lower()}.json")
    os.environ["DJANGO_SETTINGS_MODULE"] = "hosting.settings"
    os.environ["GIT_PLATFORM_REVIEW_ROUTES"] = ",".join(sorted(ROUTES))
    django.setup()
    from django.contrib.auth.models import User

    port = int(os.environ["GIT_PLATFORM_PORT"])
    if sys.argv[1:] == ["web"]:
        configure()
        call_command("serve", port=port)
        return
    try:
        socket.create_server(("127.0.0.1", port)).close()
    except OSError as error:
        raise SystemExit(f"Cannot use port {port} ({error}). Try ./start.sh with another port.")
    if not User.objects.exists():
        User.objects.create_user("demo", password="demo")
    print("Local test data only. Mirror previews and deliveries can contact external services.")
    if not USER_MANAGER.exists():
        print("Workflow execution requires a systemd user session.", file=sys.stderr)
    supervise(port)


if __name__ == "__main__":
    main()
