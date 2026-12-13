"""Repair only pinned work. Offline restore always cancels revocable publication."""

import time
from contextlib import ExitStack

from django.db import transaction

from .. import merges
from ..errors import Unavailable
from ..git import HTTP_TIMEOUT, budget, repository_path
from ..models import GatewayUpdate, Repository
from ..publication import locked
from . import access, delivery, journal, modes, storage

EXPORT_BATCH = 100


def reconcile(repo, *, disarm=False):
    with ExitStack() as stack:
        project = stack.enter_context(locked(repo))
        repo = Repository.objects.select_related("mode_record").get(pk=repo.pk)
        spaces = list(repo.space_set.order_by("pk"))
        fds = [project.fd]
        for space in spaces:
            fds.append(stack.enter_context(locked(space)).fd)
        stack.enter_context(budget(time.monotonic() + HTTP_TIMEOUT, tuple(fds)))
        if repo.mode_record.move:
            modes.finish(repo)
            repo = Repository.objects.select_related("mode_record").get(pk=repo.pk)
        if repo.mode_record.mode != "hybrid":
            return
        if disarm:
            with transaction.atomic():
                for item in (
                    repo.gatewayupdate_set.filter(state="pending")
                    .select_related("rule", "space")
                    .defer("public_pack", "pack")
                ):
                    delivery.hold(item, "Stopped after restore.")
                access.suspend(repo, None)
            return
        storage.refs(repository_path(repo))
        for space in spaces:
            if space.provisioned:
                storage.refs(repository_path(space))
        for item in repo.gatewayupdate_set.filter(state="receiving").order_by("pk"):
            journal.finish(item)
        if repo.gatewayupdate_set.filter(state="recovery_required").exists():
            raise Unavailable("Conflicting journal evidence")
    jobs = GatewayUpdate.objects.filter(repo=repo, state__in=["authorized", "installed", "pending"])
    committed = jobs.filter(state__in=["authorized", "installed"])
    prior = list(committed.order_by("pk").values_list("pk", flat=True)[:EXPORT_BATCH])
    for pk in prior:
        delivery.deliver(GatewayUpdate(pk=pk))
    # Authorized exports fence public writes. Pending exports in turn require
    # a resolved merge and must recheck the public tip after that recovery.
    with locked(repo) as project:
        repo.refresh_from_db()
        if repo.mode_record.mode == "hybrid":
            for attempt in merges.reconcile(project, operator=True):
                if attempt.status in ("publishing", "recovery_required"):
                    raise Unavailable(f"Unresolved public merge {attempt.pk}")
    pending = jobs.filter(state="pending").order_by("pk")
    for pk in pending.values_list("pk", flat=True)[: EXPORT_BATCH - len(prior)]:
        delivery.deliver(GatewayUpdate(pk=pk))
    if jobs.exists():
        raise Unavailable("Outstanding work, run reconciliation again")
