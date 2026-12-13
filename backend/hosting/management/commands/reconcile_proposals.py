from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting.errors import Problem
from hosting.merges import ensure_resolved
from hosting.models import Repository
from hosting.proposal_store import verify_all
from hosting.publication import Busy, locked


class Command(BaseCommand):
    help = "Finish a pending proposal and check all published refs in one repository."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)

    def handle(self, repo_id, **options):
        if not 0 < repo_id < 10**18:
            raise CommandError("Expected a repository ID.")
        try:
            repo = Repository.objects.get(pk=repo_id, ready=True)
            with locked(repo) as work:
                ensure_resolved(work)
                count = verify_all(work)
        except Repository.DoesNotExist:
            raise CommandError("Unknown repository.") from None
        except Busy:
            raise CommandError(f"Repository {repo_id} writer lock is busy. Try again.") from None
        except (DatabaseError, OSError, Problem):
            raise CommandError(
                f"Repository {repo_id} verification failed. Inspect the backup, refs, objects and Git locks before retrying."
            ) from None
        self.stdout.write(f"Repository {repo_id}: {count} proposal revision(s) verified.")
