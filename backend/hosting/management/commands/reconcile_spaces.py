from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting.errors import Problem
from hosting.models import Repository
from hosting.spaces.recovery import reconcile


class Command(BaseCommand):
    help = "Resume verified receives, mode moves and publication jobs for one repository."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)

    def handle(self, repo_id, **options):
        repo = Repository.objects.filter(pk=repo_id, ready=True).first()
        if not repo:
            raise CommandError("Unknown repository.")
        try:
            reconcile(repo)
        except (Problem, OSError, DatabaseError) as exc:
            raise CommandError(
                f"Repository {repo_id} was not reconciled. Check the stores and retained journal. {exc}"
            ) from exc
