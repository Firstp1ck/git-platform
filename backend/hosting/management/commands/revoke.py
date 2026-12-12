from hosting.management.operators import AccessCommand
from hosting.models import Grant


class Command(AccessCommand):
    help = "Remove this account's grant on one repository."

    def apply(self, repo, user, **options):
        Grant.objects.filter(repo=repo, user=user).delete()
