from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from hosting.errors import Problem
from hosting.models import Repository
from hosting.publication import Busy
from hosting.runner import SQL_WAIT_MS
from hosting.sandbox import Uncertain


class AutomationCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)

    def handle(self, repo_id, **options):
        if not 0 < repo_id < 10**18:
            raise CommandError("Expected a repository ID.")
        try:
            repo = Repository.objects.get(pk=repo_id, ready=True)
            # Never let SQLite contention stall cancellation polling for five seconds.
            with connection.cursor() as cursor:
                original = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
                cursor.execute(f"PRAGMA busy_timeout={SQL_WAIT_MS}")
                try:
                    self.process(repo, **options)
                finally:
                    cursor.execute(f"PRAGMA busy_timeout={original}")
        except Repository.DoesNotExist:
            raise CommandError("Unknown repository.") from None
        except Busy:
            raise CommandError(f"Repository {repo_id} is busy. Try again.") from None
        except Uncertain:
            raise CommandError(
                f"Check execution ownership and run reconcile_automation {repo_id}."
            ) from None
        except (DatabaseError, OSError, Problem):
            raise CommandError(
                f"Repository {repo_id} operation failed. Check storage and reconcile merges and automation before retrying."
            ) from None
