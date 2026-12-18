"""Offline-compatible creation and resumable moves of the ordinary Git view."""

import os
from contextlib import contextmanager

from django.conf import settings
from django.db import transaction

from .. import membership, receives
from ..actions import invalidation as actions_invalidation
from ..access import unrestricted
from ..api import available_name, endpoint
from ..collaboration import replay, submission
from ..errors import Problem, Unavailable, invalid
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
            if store:
                RepositoryMode.objects.filter(repo=repo).update(mode=mode, store=store, version=2)
            Estimate.objects.create(repo=repo, visibility_version=0, tip="")
            response = access.receipt(attempt, {"id": repo.pk})
            ordinary = settings.DATA / "repos" / f"{repo.pk}.git"
            if ordinary.parent.is_symlink():
                raise Unavailable("Repository storage")
            if os.path.lexists(ordinary):
                # SQLite can reuse the ID after a crash between rename and commit.
                storage.verify_empty(stage, ordinary)
                if store:
                    storage.rename(ordinary, root / f"{store}.git")
                else:
                    storage.sync(ordinary.parent)
            else:
                storage.rename(stage, root / f"{store or repo.pk}.git")
            return response


def clear(repo, destination):
    receives.ensure_no_mirror(repo)
    if (
        destination == "hybrid"
        and repo.mirror_set.filter(direction="pull").exclude(state="removed").exists()
    ):
        raise Problem(409, "mirror_unavailable", "Remove incoming mirrors before enabling Hybrid.")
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


@contextmanager
def fence(repo, plan):
    """The project writer is held. Stop admissions before draining space writers."""
    marker = {"draining": plan.pk}
    if not RepositoryMode.objects.filter(
        repo=repo, version=repo.mode_record.version, move__isnull=True
    ).update(move=marker):
        raise Unavailable("Repository transition")
    try:
        yield
    finally:
        # A committed move owns the barrier until its recorded refs are verified.
        RepositoryMode.objects.filter(repo=repo, move=marker).update(move=None)


def draining_project(actor, repo, plan):
    actor.revalidate()
    current = (
        Repository.objects.select_related("owner", "mode_record")
        .filter(pk=repo.pk, owner=actor.user, ready=True, mode_record__move={"draining": plan.pk})
        .first()
    )
    if not current:
        raise Unavailable("Transition barrier")
    current.mode_record.move = None
    return current


def begin(repo, plan, attempt):
    mode = repo.mode_record
    destination = plan.decision["input"]["mode"]
    clear(repo, destination)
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
    if "draining" in move:
        # No move was authorized. Leave every store and grant untouched.
        RepositoryMode.objects.filter(repo=repo, move=move).update(move=None)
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
        vis_changed = repo.visibility != visibility(destination)
        actions_invalidation.invalidate_pending(
            repo, reason="visibility_changed" if vis_changed else "mode_changed"
        )
        mode.mode = destination
        mode.store = move["store"]
        mode.move = None
        mode.branches = []
        mode.paths = []
        mode.version += 1
        mode.save()
        if vis_changed:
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
