from django.db import IntegrityError, transaction
from django.test import override_settings

from hosting.models import RepositoryMode

from .base import BackendCase


class StorageTests(BackendCase):
    @override_settings(HYBRID_ENABLED=True)
    def test_old_visibility_client_and_sql_cannot_exit_hybrid(self):
        mode = RepositoryMode.objects.get()
        repo = mode.repo
        self.assertEqual(mode.mode, "private")
        repo.visibility = "public"
        repo.save(update_fields=["visibility"])
        mode.refresh_from_db()
        self.assertEqual((mode.version, mode.mode), (2, "public"))
        mode.mode, mode.store, mode.version = "hybrid", "a" * 32, 3
        mode.save()
        self.error(self.post(self.owner, self.url + "/visibility"), 409, "mode_transition_required")
        with self.assertRaises(IntegrityError), transaction.atomic():
            repo.visibility = "private"
            repo.save(update_fields=["visibility"])
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepositoryMode.objects.update(version=1)
