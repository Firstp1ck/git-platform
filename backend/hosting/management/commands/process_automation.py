import os

from django.core.management.base import CommandError

from hosting import runner
from hosting.management.automation_commands import AutomationCommand


class Command(AutomationCommand):
    help = "Execute up to eight waiting jobs in isolated Linux scopes."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--limit", type=int, default=1)

    def process(self, repo, limit, **options):
        if os.environ.get("GIT_PLATFORM_RUNNER") != "1":
            raise CommandError("Execution disabled. Set GIT_PLATFORM_RUNNER=1 on the worker.")
        if not 1 <= limit <= 8:
            raise CommandError("Use --limit between 1 and 8.")
        with runner.exclusive(repo):
            if runner.purge(repo):
                self.stdout.write(
                    f"Repository {repo.pk} still has expired artifacts. Run again to resume jobs."
                )
                return
            for _ in range(limit):
                row = runner.process(repo)
                if not row:
                    break
                self.stdout.write(f"Repository {repo.pk} run {row.pk}: {row.status}")
