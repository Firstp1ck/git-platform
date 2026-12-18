"""Bounded operator command to fire due Actions schedules, process pending events, and expire pins."""

import json

from django.core.management.base import BaseCommand, CommandError

from hosting.actions import events
from hosting.models import Repository


class Command(BaseCommand):
    help = "Evaluate due cron schedules, fairly process pending Actions events (max 32 ops / 30 s), and expire stale source pins."

    def add_arguments(self, parser):
        parser.add_argument("--repo-id", type=int, default=None, help="Limit processing to one repository ID.")
        parser.add_argument("--limit", type=int, default=events.MAX_EVENT_OPS)
        parser.add_argument("--deadline-seconds", type=float, default=events.MAX_EVENT_SECONDS)

    def handle(self, *args, **options):
        repo = None
        if options["repo_id"] is not None:
            repo = Repository.objects.filter(pk=options["repo_id"]).first()
            if repo is None:
                raise CommandError(f"Repository {options['repo_id']} not found.")
        summary = events.process_events(
            repo=repo,
            limit=options["limit"],
            deadline_seconds=options["deadline_seconds"],
        )
        self.stdout.write(json.dumps(summary))
