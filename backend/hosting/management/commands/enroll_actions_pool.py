"""Enroll or update a Linux Actions execution pool and optionally issue a supervisor token."""

import json
import socket
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from hosting.actions import workers
from hosting.errors import Problem


def default_machine_id():
    """Return the durable host machine identity matching workers.actions.supervisor.default_machine_id()."""
    mid_file = Path("/etc/machine-id")
    if mid_file.is_file():
        raw = mid_file.read_text(encoding="utf-8", errors="ignore").strip()
        if raw:
            return f"{socket.gethostname()}-{raw[:16]}"
    return socket.gethostname()


class Command(BaseCommand):
    help = "Enroll or update a Linux Actions pool and optionally enroll a supervisor identity."

    def add_arguments(self, parser):
        parser.add_argument("name", help="Pool slug (lowercase alphanumeric/hyphen/underscore).")
        parser.add_argument("--image-digest", required=True, help="Pinned SHA-256 image digest.")
        parser.add_argument(
            "--labels",
            default="ubuntu-latest",
            help="Comma-separated runner labels (default: ubuntu-latest).",
        )
        parser.add_argument(
            "--repos",
            default="",
            help="Comma-separated eligible repository IDs, or '*' for all repositories.",
        )
        parser.add_argument("--enable", action="store_true", help="Enable the pool immediately.")
        parser.add_argument("--tenant", default="default")
        parser.add_argument("--trust-class", default="standard", choices=("standard", "isolated"))
        parser.add_argument("--egress-policy", default="deny", choices=("deny", "gateway_only"))
        parser.add_argument("--max-concurrent-jobs", type=int, default=1)
        parser.add_argument("--supervisor", default="", help="Enroll a new supervisor name and print its token once.")
        parser.add_argument(
            "--machine-id",
            default="",
            help="Durable machine identity bound to the enrolled supervisor (defaults to host machine-id).",
        )

    def handle(self, *args, **options):
        labels = [x.strip() for x in options["labels"].split(",") if x.strip()]
        raw_repos = [x.strip() for x in options["repos"].split(",") if x.strip()]
        eligible_repos = []
        for entry in raw_repos:
            if entry == "*":
                eligible_repos.append("*")
            elif entry.isdigit():
                eligible_repos.append(int(entry))
            else:
                raise CommandError(f"Invalid repository ID {entry!r}; use integer IDs or '*'.")

        try:
            pool = workers.enroll_pool(
                name=options["name"],
                labels=labels,
                eligible_repos=eligible_repos,
                image_digest=options["image_digest"],
                enabled=options["enable"],
                tenant=options["tenant"],
                trust_class=options["trust_class"],
                egress_policy=options["egress_policy"],
                max_concurrent_jobs=options["max_concurrent_jobs"],
            )
            output = {"pool": pool.name, "enabled": pool.enabled, "labels": pool.labels}
            if options["supervisor"]:
                machine_id = options["machine_id"].strip() or default_machine_id()
                sup, raw_token = workers.enroll_supervisor(
                    pool, options["supervisor"], machine_id=machine_id
                )
                output["supervisor"] = sup.name
                output["machine_id"] = sup.machine_id
                output["token"] = raw_token
        except Problem as err:
            raise CommandError(f"{err.code}: {err.detail}") from None

        self.stdout.write(json.dumps(output))
