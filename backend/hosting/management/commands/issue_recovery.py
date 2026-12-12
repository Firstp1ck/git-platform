from django.db import transaction

from hosting.credentials import replace_code
from hosting.management.operators import UserCommand, account


class Command(UserCommand):
    help = "Replace the account's single-use recovery code. Store the printed value securely."

    def handle(self, username, **options):
        with transaction.atomic():
            code = replace_code(account(username))
        self.stdout.write(code)
