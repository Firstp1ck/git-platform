import re
import sys

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import IntegrityError

from hosting.access import SLUG
from hosting.management.operators import UserCommand


class Command(UserCommand):
    help = "Create a local account with a password read from one line of stdin."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--password-stdin", action="store_true", required=True)

    def handle(self, username, **options):
        if not re.fullmatch(SLUG, username):
            raise CommandError("Expected a lowercase username slug of 1–64 characters.")
        password = sys.stdin.readline().rstrip("\r\n")
        if not password.strip() or "\0" in password:
            raise CommandError("Expected a nonblank password on stdin.")
        try:
            User.objects.create_user(username=username, password=password)
        except IntegrityError:
            raise CommandError("Account already exists.") from None
