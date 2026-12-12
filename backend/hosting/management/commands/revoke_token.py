from hosting.management.operators import UserCommand, account
from hosting.models import Token


class Command(UserCommand):
    help = "Invalidate all tokens for this user."

    def handle(self, username, **options):
        Token.objects.filter(user=account(username)).delete()
