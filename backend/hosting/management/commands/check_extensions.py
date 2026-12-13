import json

from django.core.management.base import BaseCommand, CommandError

from hosting.destinations import configuration


class Command(BaseCommand):
    help = "Validate a candidate destinations file or GIT_PLATFORM_DESTINATIONS and list approvals."

    def add_arguments(self, parser):
        parser.add_argument(
            "candidate", nargs="?", help="Absolute path to a private candidate file"
        )

    def handle(self, candidate, **options):
        state, targets = configuration(candidate)
        if state == "absent":
            raise CommandError("Pass a candidate path or set GIT_PLATFORM_DESTINATIONS.")
        if state != "ready":
            raise CommandError(
                "Invalid destinations file. Check permissions, targets and manifests."
            )
        rows = [
            {**target.approval, "manifest": target.manifest}
            for _, target in sorted(targets.items())
        ]
        self.stdout.write(json.dumps(rows))
