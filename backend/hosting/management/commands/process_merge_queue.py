from hosting.management.merge_commands import MergeCommand


class Command(MergeCommand):
    help = "Process waiting merge attempts in submission order."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--limit", type=int, default=10)
