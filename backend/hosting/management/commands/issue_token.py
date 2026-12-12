import secrets

from hosting.access import digest
from hosting.management.operators import UserCommand, account
from hosting.models import Token


class Command(UserCommand):
    help = "Issue a token for Git and the API. Store the printed value securely."

    def handle(self, username, **options):
        value = secrets.token_urlsafe(32)
        Token.objects.create(user=account(username), digest=digest(value))
        self.stdout.write(value)
