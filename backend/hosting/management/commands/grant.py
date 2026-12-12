from hosting.management.operators import AccessCommand
from hosting.models import Grant


class Command(AccessCommand):
    help = "Set repository access for an existing account."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("role", choices=Grant.Role.values)
