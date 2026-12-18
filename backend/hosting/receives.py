"""Reconcile branch and tag observations while holding the Git writer lock."""

import hashlib
import logging

from django.db import DatabaseError, transaction

from . import languages
from .actions import events as actions_events
from .errors import GIT_LIMIT, Limit, Problem, Unavailable
from .git import GitTimeout, git
from .models import LatestChange, MirrorAttempt, PendingReceive
from .publication import locked

logger = logging.getLogger(__name__)


class UnresolvedReceive(Unavailable):
    def __init__(self, repo, timeout):
        super().__init__("Pending receive reconciliation")
        self.repair = f"Repository {repo.pk} has a pending receive. Run manage.py refresh_discovery {repo.pk}."
        if timeout:
            self.repair += " The final listing timed out. Using --accept-gap loses the push time."


def snapshot(repo):
    raw = git(
        "for-each-ref",
        "--sort=refname",
        "--format=%(objectname) %(refname)",
        "refs/heads/",
        "refs/tags/",
        repo=repo,
        timeout=2,
        limit=GIT_LIMIT,
    )
    return hashlib.sha256(raw).hexdigest()


def baseline(repo):
    try:
        return snapshot(repo)
    except (Problem, OSError):
        return None


def observe(repo, kind, started):
    """Git changes have lower tie priority than every discussion and release.
    The caller holds an IMMEDIATE transaction through intent removal.
    """
    previous = LatestChange.objects.filter(repo=repo).first()
    if previous and (
        previous.at > started
        or (previous.at == started and not (kind == "merge" and previous.kind == "push"))
    ):
        return
    LatestChange.objects.update_or_create(repo=repo, defaults={"kind": kind, "at": started})


def ensure_no_mirror(repo):
    if MirrorAttempt.objects.filter(
        mirror__repo=repo, mirror__direction="pull", outcome="pending"
    ).exists():
        raise Problem(
            503, "recovery_required", f"Unresolved mirror. Run manage.py sync_mirrors {repo.pk}."
        )


def reconcile(work, *, accept_gap=False, refresh=True, mirror=False):
    if not mirror:
        ensure_no_mirror(work.repo)
    repo = work.repo
    try:
        actions_events.finish_receive(work, accept_gap=accept_gap)
        pending = PendingReceive.objects.filter(repo=repo).first()
        if not pending:
            return
        final = None
        accepted_timeout = False
        if pending.baseline is not None:
            try:
                final = snapshot(repo)
            except Limit:
                pass
            except GitTimeout:
                if not accept_gap:
                    raise
                accepted_timeout = True
        changed = final is not None and pending.baseline != final
        with transaction.atomic():
            if changed:
                observe(repo, "push", pending.started)
            if changed or final is None:
                languages.invalidate(repo)
            pending.delete()
    except (Problem, OSError, DatabaseError) as error:
        failure = UnresolvedReceive(repo, isinstance(error, GitTimeout))
        logger.error(failure.repair)
        raise failure from error
    if final is None:
        logger.warning(
            "Repository %s push time is unknown. Run manage.py refresh_discovery %s.",
            repo.pk,
            repo.pk,
        )
        return "accepted_timeout" if accepted_timeout else "gap"
    if changed and refresh:
        languages.refresh(repo, work=work)


def finish(work):
    try:
        reconcile(work)
    except UnresolvedReceive:
        # Git may have acknowledged the update. Keep the pending record
        # and let the next lock holder repair the observation.
        pass


def after_transport_failure(repo):
    # A killed process group can still have surviving descendants. A new
    # lock is proof that the last inherited writer descriptor has closed.
    try:
        with locked(repo, deadline=0) as work:
            finish(work)
    except (Problem, OSError):
        logger.warning(
            "Repository %s writer not confirmed stopped. Run manage.py refresh_discovery %s.",
            repo.pk,
            repo.pk,
        )
