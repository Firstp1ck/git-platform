"""Repository members can inspect cache metadata. Only administrators can evict entries."""

from django.conf import settings
from django.utils import timezone

from ..api import newest
from ..errors import Problem, missing
from ..membership import log
from ..models import CacheEntry
from . import cache_store


def listing(repo, before):
    now = timezone.now()

    def serialize(entry):
        expires = entry.used_at + cache_store.IDLE
        protected_until = entry.used_at + cache_store.LEASE
        return {
            "id": entry.pk,
            "key": entry.key,
            "scope": entry.scope,
            "version": entry.version,
            "size": entry.size,
            "finalized_at": entry.finalized_at,
            "used_at": entry.used_at,
            "expires_at": expires,
            "protected_until": protected_until,
            "expired": now >= expires,
            "protected": now < protected_until,
        }

    return newest(CacheEntry.objects.filter(repo=repo, state="finalized"), before, serialize)


def usage(repo):
    return {
        **cache_store.usage(CacheEntry.objects.filter(repo=repo)),
        "entry_limit_bytes": cache_store.entry_limit(),
        "repository_limit_bytes": settings.ACTIONS_CACHE_BYTES,
        "repository_limit_entries": cache_store.MAX_ENTRIES,
        "installation_limit_bytes": settings.ACTIONS_CACHE_TOTAL_BYTES,
    }


def delete(repo, user, cache_id):
    entry = CacheEntry.objects.filter(repo=repo, pk=cache_id, state="finalized").first()
    if entry is None:
        raise missing()
    if not cache_store.evict_unleased(entry, timezone.now()):
        raise Problem(409, "actions_cache_in_use", "This cache entry is in use. Try again later.")
    log(repo, user, "Delete Actions cache", str(cache_id))
    return {"id": cache_id}
