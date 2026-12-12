import re

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from hosting.access import SLUG
from hosting.errors import Problem
from hosting.membership import grant
from hosting.models import Repository


def account(username):
    try:
        return User.objects.get(username=username, is_active=True)
    except User.DoesNotExist:
        raise CommandError("Unknown or inactive account.") from None


class UserCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("username")


class AccessCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("repository", metavar="OWNER/REPO")
        parser.add_argument("username")

    @transaction.atomic
    def handle(self, repository, username, role="none", **options):
        if not re.fullmatch(f"{SLUG}/{SLUG}", repository):
            raise CommandError("Expected OWNER/REPO.")
        owner, name = repository.split("/")
        try:
            repo = Repository.objects.get(owner__username=owner, name=name, ready=True)
        except Repository.DoesNotExist:
            raise CommandError("Unknown repository.") from None
        try:
            grant(repo, None, username, role)
        except Problem as error:
            raise CommandError(error.detail) from error
