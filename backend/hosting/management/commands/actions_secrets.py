"""Report on and rotate the keys of Actions secrets.

`status` counts secrets per key ID and names secrets whose key is missing from the key file.
`rewrap` encrypts every secret not under the active key again under it, in batches that each
commit on their own; it keeps versions and is safe to repeat after an interruption.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from hosting.actions import secret_store
from hosting.errors import Problem


class Command(BaseCommand):
    help = "Report Actions secret keys (status) or move secrets to the active key (rewrap)."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("status", "rewrap"))
        parser.add_argument(
            "--batch",
            type=int,
            default=secret_store.REWRAP_BATCH,
            help="Secrets per rewrap transaction (1..1000).",
        )

    def handle(self, *args, **options):
        if not 1 <= options["batch"] <= 1000:
            raise CommandError("--batch must be between 1 and 1000.")
        try:
            keys = secret_store.load_keys()
        except Problem as problem:
            raise CommandError(problem.detail) from None
        if options["action"] == "status":
            summary = secret_store.status(keys)
        else:
            summary = secret_store.rewrap(keys, batch=options["batch"])
        self.stdout.write(json.dumps(summary))
