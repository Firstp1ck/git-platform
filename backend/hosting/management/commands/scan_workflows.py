from hosting.management.automation_commands import AutomationCommand
from hosting.observations import scan


class Command(AutomationCommand):
    help = "Observe current branch, PR and schedule changes. Intermediate pushes can be missed."

    def process(self, repo, **options):
        examined, admitted, pending = scan(repo)
        self.stdout.write(
            f"Repository {repo.pk}: examined {examined}, admitted {admitted}, pending {pending}."
        )
