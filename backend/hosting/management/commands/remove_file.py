import re

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django.utils import timezone

from hosting.collaboration import ID
from hosting.models import StoredFile


class Command(BaseCommand):
    help = "Withdraw a file permanently. Stop the host and queue before running this command."

    def add_arguments(self, parser):
        parser.add_argument("repo_id")
        parser.add_argument("file_id")
        parser.add_argument("--sha256", required=True)

    def handle(self, repo_id, file_id, sha256, **options):
        if not all(re.fullmatch(ID, value) for value in (repo_id, file_id)) or not re.fullmatch(
            r"[0-9a-f]{64}", sha256
        ):
            raise CommandError("Expected positive IDs and an exact lowercase SHA-256 digest.")
        try:
            with transaction.atomic():
                row = StoredFile.objects.filter(pk=file_id, repo_id=repo_id, sha256=sha256).first()
                if row is None:
                    raise CommandError("Check the repository, file ID and digest.")
                if row.removed_at is None:
                    # SQLite removes the bytes and audits the transition atomically.
                    row.removed_at = timezone.now()
                    row.save(update_fields=["removed_at"])
        except DatabaseError as error:
            raise CommandError(
                f"Could not withdraw file {file_id} in repository {repo_id}."
            ) from error
        self.stdout.write(f"Repository {repo_id} file {file_id} SHA-256 {sha256}")
