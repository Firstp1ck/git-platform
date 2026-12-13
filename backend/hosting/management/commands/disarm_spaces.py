from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.db.models import Q

from hosting.errors import Problem
from hosting.models import Repository
from hosting.spaces.recovery import reconcile


class Command(BaseCommand):
    help = "Offline after restore. Seal private work and revoke grants before reconciliation."

    def handle(self, **options):
        for repo in Repository.objects.filter(
            Q(mode_record__mode="hybrid") | Q(mode_record__move__isnull=False)
        ).order_by("pk"):
            try:
                reconcile(repo, disarm=True)
            except (Problem, OSError, DatabaseError) as exc:
                raise CommandError(
                    f"Do not restart. Disarm failed for repository {repo.pk}. {exc}"
                ) from exc
