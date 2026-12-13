from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting.errors import Problem
from hosting.mirrors.worker import scan
from hosting.models import Repository


class Command(BaseCommand):
    help = "Check due repository mirrors and reconcile interrupted transfers."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)

    def handle(self, repo_id, **options):
        try:
            if (
                not 0 < repo_id < 2**53
                or not Repository.objects.filter(pk=repo_id, ready=True).exists()
            ):
                raise CommandError("Unknown repository.")
            for pk, state, result in scan(repo_id):
                self.stdout.write(f"Mirror {pk} {state} {result}")
        except (DatabaseError, OSError, Problem):
            raise CommandError(
                f"Mirror check incomplete. Check storage and run sync_mirrors {repo_id}."
            ) from None
