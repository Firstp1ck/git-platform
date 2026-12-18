from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.db.models import Min

from hosting.errors import Problem
from hosting.merges import dispatch, reconcile
from hosting.models import MergeAttempt, Repository
from hosting.publication import Busy, locked
from hosting.receives import UnresolvedReceive


class MergeCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)

    def handle(self, repo_id, limit=None, **options):
        if limit is not None and not 1 <= limit <= 50:
            raise CommandError("Use --limit between 1 and 50.")
        if not 0 < repo_id < 10**18:
            raise CommandError("Expected a repository ID.")
        try:
            repo = Repository.objects.get(pk=repo_id, ready=True)
            self.process(repo, limit)
        except Repository.DoesNotExist:
            raise CommandError("Unknown repository.") from None
        except UnresolvedReceive as error:
            raise CommandError(error.repair) from None
        except Busy:
            raise CommandError(f"Repository {repo_id} writer lock is busy. Try again.") from None
        except (DatabaseError, OSError, Problem):
            raise CommandError(
                f"Repository {repo_id} operation failed. Run reconcile_merges before retrying."
            ) from None

    def front(self, repo, yielded):
        """The oldest waiting entry of the first target branch that has not yielded in this run.

        Only the front entry of a target is ever dispatched, so a later entry cannot overtake it.
        """
        fronts = (
            MergeAttempt.objects.filter(pull__repo=repo, status="waiting", queued=True)
            .values("target_ref")
            .annotate(first=Min("pk"))
            .order_by("first")
        )
        pk = next((row["first"] for row in fronts if row["target_ref"] not in yielded), None)
        return pk and MergeAttempt.objects.select_related("actor", "pull").get(pk=pk)

    def process(self, repo, limit):
        count = 0
        unresolved = False
        # Targets whose front entry is still waiting for its queue checks give the others a turn.
        yielded = set()
        # Release between jobs so a pending push, revocation or cancellation
        # can take effect before the next independently authorized publication.
        for _ in range(limit or 1):
            with locked(repo) as work:
                rows = reconcile(work, operator=limit is None)
                for row in rows:
                    self.report(repo, row)
                count += len(rows)
                unresolved = any(row.status == "recovery_required" for row in rows)
                if unresolved:
                    break
                if any(row.status == "publishing" for row in rows):
                    raise CommandError(f"Verification timed out. Run reconcile_merges {repo.pk}.")
                if limit is None:
                    break
                attempt = self.front(repo, yielded)
                if not attempt:
                    break
                dispatch(work, attempt)
                self.report(repo, attempt)
                if attempt.status == "waiting":
                    yielded.add(attempt.target_ref)
                    continue
                if attempt.status == "publishing":
                    raise CommandError(f"Verification timed out. Run reconcile_merges {repo.pk}.")
                count += 1
                unresolved = attempt.status == "recovery_required"
                if unresolved:
                    break
        self.stdout.write(f"Repository {repo.pk}: {count} attempt(s) processed.")
        if unresolved:
            raise CommandError(f"Repository {repo.pk} needs operator recovery.")

    def report(self, repo, row):
        self.stdout.write(f"Repository {repo.pk} attempt {row.pk}: {row.status}")
