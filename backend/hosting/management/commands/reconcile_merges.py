from hosting.management.merge_commands import MergeCommand


class Command(MergeCommand):
    help = "Reconcile interrupted merges against Git evidence without republishing."
