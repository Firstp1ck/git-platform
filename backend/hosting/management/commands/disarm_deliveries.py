from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting.delivery import disarm
from hosting.models import Repository


class Command(BaseCommand):
    help = (
        "Retire every subscription and reconcile interrupted sends offline before restore startup."
    )

    def handle(self, **options):
        hooks = stopped = interrupted = 0
        try:
            for pk in Repository.objects.order_by("pk").values_list("pk", flat=True):
                count, pending, sending = disarm(pk)
                hooks += count
                stopped += pending
                interrupted += sending
        except (DatabaseError, OSError):
            raise CommandError(
                "Disarm incomplete. Check storage and repeat before enabling delivery."
            ) from None
        self.stdout.write(
            f"Retired {hooks} subscriptions, stopped {stopped} deliveries, recorded {interrupted} interruptions."
        )
