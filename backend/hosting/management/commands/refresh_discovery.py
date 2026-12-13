from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from hosting import languages, receives
from hosting.errors import Limit, Problem
from hosting.models import Repository
from hosting.publication import Busy, locked


class Command(BaseCommand):
    help = "Reconcile interrupted receives and rebuild repository language estimates."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", nargs="?", type=int)
        parser.add_argument("--all", action="store_true")
        parser.add_argument(
            "--accept-gap",
            action="store_true",
            help="If a pending final listing times out again, lose its push time.",
        )

    def handle(self, repo_id, accept_gap, **options):
        if options["all"] == (repo_id is not None) or (accept_gap and options["all"]):
            raise CommandError("Use one repository ID or --all. --accept-gap requires one ID.")
        rows = Repository.objects.filter(ready=True).order_by("pk")
        if repo_id is not None:
            if not 0 < repo_id < 10**18:
                raise CommandError("Expected a repository ID.")
            rows = rows.filter(pk=repo_id)
        # Exhaust the SELECT before taking locks or starting Git processes.
        ids = list(rows.values_list("pk", flat=True))
        if repo_id is not None and not ids:
            raise CommandError(f"Unknown repository {repo_id}.")
        counts = {"refreshed": 0, "incomplete": 0, "failed": 0}
        for pk in ids:
            try:
                repo = rows.get(pk=pk)
                with locked(repo) as work:
                    if languages.publishing().filter(pull__repo=repo).exists():
                        raise CommandError(f"Unresolved publication. Run reconcile_merges {pk}.")
                    gap = receives.reconcile(work, accept_gap=accept_gap, refresh=False)
                    if gap:
                        self.stdout.write(f"Repository {pk} push time is unknown.")
                    if gap == "accepted_timeout":
                        state = "incomplete"
                    else:
                        languages.rebuild(work)
                        state = "refreshed"
            except Limit:
                state = "incomplete"
            except (
                Problem,
                DatabaseError,
                OSError,
                CommandError,
                Repository.DoesNotExist,
            ) as error:
                state = "failed"
                if isinstance(error, receives.UnresolvedReceive):
                    reason = error.repair
                elif isinstance(error, Busy):
                    reason = "Writer lock is busy."
                elif isinstance(error, (CommandError, Problem)):
                    reason = str(error)
                else:
                    reason = "Storage operation failed."
                self.stderr.write(f"Repository {pk} failed. {reason}")
            counts[state] += 1
            if state != "failed":
                self.stdout.write(f"Repository {pk} {state}.")
        self.stdout.write(", ".join(f"{number} {state}" for state, number in counts.items()))
        if counts["failed"]:
            raise CommandError("Some repositories could not be refreshed.")
