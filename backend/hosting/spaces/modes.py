"""Offline-compatible creation and resumable moves of the ordinary Git view."""

import os

from django.conf import settings
from django.db import transaction

from .. import membership
from ..access import unrestricted
from ..api import available_name, endpoint
from ..collaboration import replay, submission
from ..errors import Unavailable, invalid
from ..git import opaque_store
from ..models import (
    Estimate,
    GatewayUpdate,
    MergeAttempt,
    PendingReceive,
    ProposalRevision,
    Receipt,
    Repository,
    RepositoryMode,
    SpacePlan,
)
from . import access, storage

MODES = ("private", "public", "hybrid")


def visibility(mode):
    return "private" if mode == "private" else "public"


def validate(mode):
    if mode not in MODES:
        raise invalid()
    if mode == "hybrid":
        access.check_enabled()


@endpoint("POST")
def create(request):
    actor = request.principal
    unrestricted(actor)
    attempt, data = submission(request, "name", "mode")
    name = membership.slug(data["name"])
    mode = data["mode"]
    validate(mode)
    with transaction.atomic():
        actor.revalidate()
        if saved := replay(attempt):
            return saved
        available_name(actor.user, name)
    store = storage.opaque() if mode == "hybrid" else None
    root = settings.DATA / ("hybrid" if store else "repos")
    if root.is_symlink():
        raise Unavailable("Repository storage")
    root.mkdir(mode=0o700, exist_ok=True)
    with storage.stage() as stage:
        storage.sync_tree(stage)
        with transaction.atomic():
            actor.revalidate()
            if saved := replay(attempt):
                return saved
            available_name(actor.user, name)
            repo = Repository.objects.create(
                owner=actor.user, name=name, visibility=visibility(mode), ready=True
            )
            storage.rename(stage, root / f"{store or repo.pk}.git")
            if store:
                RepositoryMode.objects.filter(repo=repo).update(mode=mode, store=store, version=2)
            Estimate.objects.create(repo=repo, visibility_version=0, tip="")
            return access.receipt(attempt, {"id": repo.pk})


def clear(repo):
    if (
        MergeAttempt.objects.filter(
            pull__repo=repo, status__in=("waiting", "publishing", "recovery_required")
        ).exists()
        or ProposalRevision.objects.filter(repo=repo, pack__isnull=False).exists()
        or PendingReceive.objects.filter(repo=repo).exists()
        or GatewayUpdate.objects.filter(
            repo=repo, state__in=["receiving", "authorized", "installed", "recovery_required"]
        ).exists()
    ):
        raise Unavailable("Unresolved repository work")


def begin(repo, plan, attempt):
    clear(repo)
    mode = repo.mode_record
    destination = plan.decision["input"]["mode"]
    mode.move = dict(
        plan=plan.pk,
        request=str(attempt.request_id),
        digest=attempt.payload_digest,
        destination=destination,
        store=storage.opaque() if destination == "hybrid" else None,
        refs=plan.decision["git"]["refs"],
    )
    mode.save(update_fields=["move"])


def finish(repo):
    mode = RepositoryMode.objects.get(repo=repo)
    move = mode.move
    if not move:
        return
    ordinary = settings.DATA / "repos" / f"{repo.pk}.git"
    destination = move["destination"]
    source = opaque_store("hybrid", mode.store) if mode.store else ordinary
    target = opaque_store("hybrid", move["store"]) if move["store"] else ordinary
    target.parent.mkdir(mode=0o700, exist_ok=True)
    if (
        source.is_symlink()
        or target.is_symlink()
        or source.parent.is_symlink()
        or target.parent.is_symlink()
    ):
        raise Unavailable("Unsafe repository move")
    if source != target and source.exists():
        if storage.refs(source) != move["refs"]:
            raise Unavailable("Repository changed before move")
        storage.rename(source, target)
    if storage.refs(target) != move["refs"] or (source != target and os.path.lexists(source)):
        raise Unavailable("Repository move verification")
    storage.sync(source.parent)
    storage.sync(target.parent)
    with transaction.atomic():
        mode.refresh_from_db()
        if mode.move != move:
            raise Unavailable("Repository move evidence")
        plan = SpacePlan.objects.get(pk=move["plan"], repo=repo)
        if mode.mode == "hybrid":
            for update in repo.gatewayupdate_set.filter(state="pending").defer(
                "pack", "public_pack"
            ):
                update.state = "held"
                update.detail = "Stopped on mode change."
                update.save(update_fields=["state", "detail"])
            access.suspend(repo, plan.actor)
        mode.mode = destination
        mode.store = move["store"]
        mode.move = None
        mode.branches = []
        mode.paths = []
        mode.version += 1
        mode.save()
        if repo.visibility != visibility(destination):
            repo.visibility = visibility(destination)
            repo.save(update_fields=["visibility"])
        membership.log(repo, plan.actor, "Set repository mode", destination)
        result = {"ok": True, "space": None}
        plan.receipt = Receipt.objects.create(
            author=plan.actor,
            request_id=move["request"],
            payload_digest=move["digest"],
            endpoint=f"/api/v1/repos/{repo.pk}/space-confirm",
            response=result,
        )
        plan.save(update_fields=["receipt"])
        return result
