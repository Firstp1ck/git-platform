from hosting.credentials import revoke_all
from hosting.management.operators import UserCommand, account


class Command(UserCommand):
    help = "Invalidate all tokens for this user."

    def handle(self, username, **options):
        revoke_all(account(username))
