from hosting import runner
from hosting.management.automation_commands import AutomationCommand


class Command(AutomationCommand):
    help = "Clean up interrupted automation without executing jobs."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--cancel-waiting", action="store_true")

    def process(self, repo, cancel_waiting, **options):
        with runner.exclusive(repo):
            count = runner.reconcile(repo, cancel_waiting)
            runner.purge(repo)
            self.stdout.write(f"Repository {repo.pk}: reconciled {count}.")
