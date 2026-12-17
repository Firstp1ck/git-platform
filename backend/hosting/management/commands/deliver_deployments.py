import os

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from hosting.actions.deployment_requests import deliver
from hosting.models import Repository


class Command(BaseCommand):
    help = "Send one bounded batch of a repository's deployment requests and check unresolved ones."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)
        parser.add_argument("--limit", type=int, default=10)

    def handle(self, repo_id, limit, **options):
        if os.environ.get("GIT_PLATFORM_DELIVERY") != "1":
            raise CommandError("Delivery disabled. Set GIT_PLATFORM_DELIVERY=1 on the worker.")
        if not 1 <= limit <= 50 or not 0 < repo_id < 10**18:
            raise CommandError("Expected a repository ID and --limit between 1 and 50.")
        try:
            with connection.cursor() as cursor:
                original = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
                cursor.execute("PRAGMA busy_timeout=300")
                try:
                    if not Repository.objects.filter(pk=repo_id, ready=True).exists():
                        raise CommandError("Unknown repository.")
                    count, checks = deliver(repo_id, limit)
                finally:
                    cursor.execute(f"PRAGMA busy_timeout={original}")
        except (DatabaseError, OSError):
            raise CommandError(
                "Deployment delivery failed. Check storage and retry; open attempts end unresolved."
            ) from None
        self.stdout.write(f"Repository {repo_id} deployment requests sent: {count}, receiver checks: {checks}")
