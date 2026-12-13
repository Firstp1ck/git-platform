import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from hosting.models import RepositoryMode
from hosting.spaces.storage import sync


class Command(BaseCommand):
    help = "Offline only. Back up the entire installation before upgrading to Hybrid storage."

    def handle(self, **options):
        if settings.HYBRID_ENABLED:
            return
        if RepositoryMode._meta.db_table not in connection.introspection.table_names():
            raise CommandError("Apply migration 0014 before enabling Hybrid storage.")
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if cursor.fetchone()[0]:
                raise CommandError("Stop every server and database user first.")
        connection.close()
        old, new = settings.LEGACY_DATABASE, settings.HYBRID_DATABASE
        if old.is_symlink() or any(
            os.path.lexists(str(old) + suffix) for suffix in ("-wal", "-shm", "-journal")
        ):
            raise CommandError("Check for active SQLite users and make an offline backup.")
        for name in ("repos", "spaces", "hybrid", "staging"):
            root = settings.DATA / name
            if root.is_symlink():
                raise CommandError("Storage directories must be local and independent.")
            root.mkdir(mode=0o700, exist_ok=True)
            if root.stat().st_dev != settings.DATA.stat().st_dev:
                raise CommandError("Use one filesystem for all stores.")
        new.parent.mkdir(mode=0o700)
        sync(settings.DATA)
        old.rename(new)
        sync(new)
        sync(new.parent)
        old.mkdir(mode=0o700)
        sync(settings.DATA)
        marker = new.parent / "ready"
        marker.touch(mode=0o600, exist_ok=False)
        sync(marker)
        sync(new.parent)
