from django.core.management.base import CommandError
from django.db import transaction

from hosting.credentials import issue_token
from hosting.errors import Limit
from hosting.management.operators import UserCommand, account


class Command(UserCommand):
    help = "Issue a token for Git and the API. Store the printed value securely."

    def handle(self, username, **options):
        try:
            with transaction.atomic():
                _, value = issue_token(account(username))
        except Limit as error:
            raise CommandError("Revoke a token before issuing another.") from error
        self.stdout.write(value)
