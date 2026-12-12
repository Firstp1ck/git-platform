import re

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from hosting.access import SLUG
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

    def handle(self, repository, username, **options):
        if not re.fullmatch(f"{SLUG}/{SLUG}", repository):
            raise CommandError("Expected OWNER/REPO.")
        owner, name = repository.split("/")
        try:
            repo = Repository.objects.get(owner__username=owner, name=name, ready=True)
        except Repository.DoesNotExist:
            raise CommandError("Unknown repository.") from None
        user = account(username)
        if repo.owner_id == user.pk:
            raise CommandError("The owner's access is permanent.")
        self.apply(repo, user, **options)
