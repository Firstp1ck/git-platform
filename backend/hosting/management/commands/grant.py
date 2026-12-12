from hosting.management.operators import AccessCommand
from hosting.models import Grant


class Command(AccessCommand):
    help = "Set repository access for an existing account."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("role", choices=Grant.Role.values)

    def apply(self, repo, user, role, **options):
        Grant.objects.update_or_create(repo=repo, user=user, defaults={"role": role})
