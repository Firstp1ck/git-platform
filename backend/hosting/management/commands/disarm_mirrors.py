from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting.mirrors.worker import disarm
from hosting.models import Mirror


class Command(BaseCommand):
    help = "Pause mirrors and void approvals offline after restoring a backup."

    def handle(self, **options):
        try:
            ids = (
                Mirror.objects.exclude(state="removed").values_list("repo_id", flat=True).distinct()
            )
            for pk in list(ids):
                disarm(pk)
                self.stdout.write(f"Repository {pk} disarmed.")
        except (DatabaseError, OSError):
            raise CommandError(
                "Check storage and repeat disarm_mirrors before restarting the timer."
            ) from None
