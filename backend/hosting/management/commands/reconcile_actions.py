"""Bounded Actions lease/log reconciliation command (30s deadline, max 32 ops, runs with execution disabled)."""

import json

from django.core.management.base import BaseCommand, CommandError

from hosting.actions import workers
from hosting.models import Repository


class Command(BaseCommand):
    help = "Fence expired Actions leases, time out stale waits, and purge expired logs (max 32 ops, 30s)."

    def add_arguments(self, parser):
        parser.add_argument("--repo", type=int, default=None, help="Optional repository ID filter.")
        parser.add_argument(
            "--limit",
            type=int,
            default=workers.MAX_RECONCILE_OPS,
            help=f"Maximum operations per invocation (1..{workers.MAX_RECONCILE_OPS}).",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        if not 1 <= limit <= workers.MAX_RECONCILE_OPS:
            raise CommandError(f"--limit must be between 1 and {workers.MAX_RECONCILE_OPS}.")
        repo = None
        if options["repo"] is not None:
            repo = Repository.objects.filter(pk=options["repo"]).first()
            if repo is None:
                raise CommandError("Repository not found.")
        summary = workers.reconcile(
            repo=repo, limit=limit, deadline_seconds=workers.MAX_RECONCILE_SECONDS
        )
        self.stdout.write(json.dumps(summary))
