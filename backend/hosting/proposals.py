"""Explicit publication from a contributor's direct fork, with consent bound to both tips."""

import hashlib
import re
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from uuid import uuid4

from django.db import transaction
from django.db.models import Q, Sum

from . import merges, reviews
from .actions import events as actions_events
from . import proposal_store as store
from .access import SLUG, authorized, forbidden
from .api import endpoint, fields, optional_fields, positive, read_snapshot
from .collaboration import record, replay, submission
from .errors import Limit, Problem, Unavailable, bounded, invalid
from .git import READ_TIMEOUT, budget
from .inbox import deliver
from .models import Fork, MergeAttempt, PendingReceive, ProposalRevision, Pull, Repository
from .participation import require_proposer, sources, visibility_changed
from .publication import LOCK_TIMEOUT, OID, Busy, locked
from .sources import resolve
from .workflows import version

SELECTION = ("source_id", "base", "head")
PUBLICATION = (
    *SELECTION,
    "upstream_name",
    "base_oid",
    "head_oid",
    "visibility_version",
    "source_visibility_version",
    "generation",
    "confirm",
)


def unavailable():
    return Problem(
        409, "proposal_unavailable", "Check the published revision and the pull request state."
    )


def changed():
    return Problem(409, "revision_changed", "Refresh the comparison and review both tips.")


@endpoint("GET", manual_repo=True, atomic_read=True)
def picker(request, pk):
    fields(request)
    actor = request.principal
    repo = authorized(actor, pk=pk)
    require_proposer(actor, repo)
    rows = sources(repo, actor).order_by("target_id").values_list("target_id", "target__name")
    return {"items": [dict(id=k, name=name) for k, name in bounded(list(rows[:1001]))]}


@dataclass
class Selection:
    repo: Repository
    fork: Fork
    pull: Pull | None
    pin: ProposalRevision | None

    @property
    def generation(self):
        return self.pull.lifecycle.generation if self.pull else 0

    @property
    def versions(self):
        return self.repo.visibility_version, self.fork.target.visibility_version


def select(actor, pk, number, data, receipt, previous=None):
    actor.revalidate()
    repo = authorized(actor, pk=pk)
    if repo.mode_record.mode == "hybrid":
        raise forbidden()
    require_proposer(actor, repo)
    pull = reviews.get_pull(repo, number) if number else None
    if pull:
        if not pull.external:
            raise unavailable()
        if pull.author_id != actor.user.pk:
            raise forbidden()
    edge = sources(repo, actor).select_related("target").filter(target_id=data["source_id"]).first()
    if not edge or (previous and edge.pk != previous.fork.pk):
        raise Problem(404, "fork_not_found", "Fork not found.")
    versions = (repo.visibility_version, edge.target.visibility_version)
    audience_changed = previous and (
        versions != previous.versions or repo.name != previous.repo.name
    )
    if receipt and (saved := replay(receipt)):
        # Only the invocation that just committed the receipt has a PK.
        # A later exact retry can recover it under the current permissions.
        if receipt.pk and audience_changed:
            raise visibility_changed()
        return None, saved
    pin = store.current(pull, require_ready=False) if pull else None
    selection = Selection(repo, edge, pull, pin)
    if pin and (pin.fork_id != edge.pk or pin.branch != data["head"] or pull.base != data["base"]):
        raise invalid()
    if audience_changed or (receipt and data["upstream_name"] != repo.name):
        raise visibility_changed()
    if receipt and versions != (
        data["visibility_version"],
        data["source_visibility_version"],
    ):
        raise visibility_changed()
    if pin and not pin.ready:
        raise Unavailable("Proposal import")
    if pull and pull.lifecycle.state != "open":
        raise unavailable()
    if receipt and data["generation"] != selection.generation:
        raise changed()
    return selection, None


@contextmanager
def writers(selection):
    repos = sorted((selection.repo, selection.fork.target), key=lambda repo: repo.pk)
    until = time.monotonic() + LOCK_TIMEOUT
    with ExitStack() as stack:
        works = {repo.pk: stack.enter_context(locked(repo, deadline=until)) for repo in repos}
        if time.monotonic() >= until:
            raise Busy()
        deadline = time.monotonic() + READ_TIMEOUT
        for work in works.values():
            work.deadline = deadline
        with budget(deadline, tuple(work.fd for work in works.values())):
            yield works[selection.repo.pk], works[selection.fork.target_id]


def unresolved(repo):
    return (
        PendingReceive.objects.filter(repo=repo).exists()
        or ProposalRevision.objects.filter(repo=repo, pack__isnull=False).exists()
        or MergeAttempt.objects.filter(pull__repo=repo)
        .filter(
            Q(status__in=["publishing", "recovery_required"]) | Q(status="waiting", queued=False)
        )
        .exists()
    )


def compare(target, source, selection, data, publish):
    base = resolve(target, "branch", data["base"])
    head = resolve(source, "branch", data["head"])
    if publish and (base != data["base_oid"] or head != data["head_oid"]):
        raise changed()
    if not base or not head:
        raise Problem(404, "ref_not_found", "Branch not found.")
    if selection.pin:
        if selection.pin.head_oid == head:
            raise unavailable()
        if store.inspect_ref(target, selection.pin.ref) != selection.pin.head_oid:
            raise Unavailable("Published revision")
    result = store.snapshot(target, source, base, head, reviews.changes)
    if (
        target.ref("refs/heads/" + data["base"]) != base
        or source.ref("refs/heads/" + data["head"]) != head
    ):
        raise changed()
    return result


def admit(selection, user, data, pack, ref):
    repo, pull = selection.repo, selection.pull
    rows = ProposalRevision.objects.filter(repo=repo)
    if rows.aggregate(total=Sum("size", default=0))["total"] + len(pack) > 1024**3:
        raise Limit()
    generation = selection.generation + 1
    if pull:
        if pull.revisions.count() >= 20:
            raise Limit()
        for waiting in pull.mergeattempt_set.filter(status="waiting"):
            merges.transition(waiting, "stale", "The author published a new revision.")
        kind = "fork_update"
    else:
        first = rows.filter(generation=1)
        if first.count() >= 100 or first.filter(pull__author=user).count() >= 10:
            raise Limit()
        pull = reviews.create_pull(
            repo,
            user,
            emit_action_event=False,
            request_id=uuid4(),
            base=data["base"],
            head=user.username + ":" + data["head"],
            title=data["title"],
            body=data["body"],
        )
        kind = "fork_pull"
    if ref != f"{store.PREFIX}/{pull.number}/{generation}":
        raise changed()
    ProposalRevision.objects.create(
        repo=repo,
        pull=pull,
        fork=selection.fork,
        branch=data["head"],
        generation=generation,
        ref=ref,
        base_oid=data["base_oid"],
        head_oid=data["head_oid"],
        size=len(pack),
        sha256=hashlib.sha256(pack).hexdigest(),
        pack=pack,
    )
    actions_events.capture_sql_event(
        repo,
        "pull_request",
        "opened" if kind == "fork_pull" else "synchronize",
        f"proposal:{pull.pk}:{generation}",
        actor=user,
        ref=f"refs/heads/{pull.base}",
        pull_number=pull.number,
        pull_generation=generation,
        base_oid=data["base_oid"],
        head_oid=data["head_oid"],
        payload={
            "number": pull.number,
            "generation": generation,
            "proposal_ref": ref,
            "external": True,
        },
    )
    deliver(repo, kind, pull.number, user, repo.owner_id)
    return dict(number=pull.number, generation=generation, head_oid=data["head_oid"])


def process(request, pk, number, data, receipt=None):
    actor = request.principal
    context = transaction.atomic if receipt else read_snapshot
    data["source_id"] = positive(data["source_id"])
    args = (actor, pk, number, data, receipt)
    with context():
        initial, saved = select(*args)
        if saved:
            return saved
    try:
        with writers(initial) as (target, source):
            with context():
                current, saved = select(*args, initial)
                if saved:
                    return saved
                if not receipt and (unresolved(current.repo) or unresolved(current.fork.target)):
                    raise Unavailable("Unresolved repository writer")
            if receipt:
                for work in (target, source):
                    merges.ensure_resolved(work)
                with context():
                    current, saved = select(*args, initial)
                    if saved:
                        return saved
                    proposed = number or current.repo.pull_set.count() + 1
                    ref = f"{store.PREFIX}/{proposed}/{current.generation + 1}"
            pack, revision = compare(target, source, current, data, receipt is not None)
            if receipt and store.inspect_ref(target, ref) is not None:
                raise Unavailable("Proposal namespace verification")
            with context():
                checked, saved = select(*args, current)
                if saved:
                    return saved
                if not receipt:
                    return dict(
                        **data,
                        **revision,
                        generation=checked.generation,
                        upstream_name=checked.repo.name,
                        visibility_version=checked.repo.visibility_version,
                        source_visibility_version=checked.fork.target.visibility_version,
                    )
                result = record(receipt, admit, checked, actor.user, data, pack, ref)
            store.recover(target)
    except (Problem, OSError):
        # Recheck even failed reads. A retry may have committed while
        # waiting for the two writers, or the audience may have changed.
        with context():
            _, saved = select(*args, initial)
            if saved:
                return saved
        raise
    with read_snapshot():
        # The durable publication survives losing either credential or
        # audience during indexing, but a delayed response still needs access.
        select(*args, initial)
    return result


@endpoint("GET", manual_repo=True)
def preview(request, pk):
    data = optional_fields(request, *SELECTION, optional=("number",))
    number = positive(data.pop("number")) if "number" in data else None
    return process(request, pk, number, data)


@endpoint("POST", manual_repo=True)
def publish(request, pk, number=None):
    extra = () if number else ("title", "body")
    receipt, data = submission(request, *PUBLICATION, *extra)
    if not re.fullmatch(SLUG, data["upstream_name"]):
        raise invalid()
    if data["confirm"] != "publish-history" or not all(
        re.fullmatch(OID, data[key]) for key in ("base_oid", "head_oid")
    ):
        raise invalid()
    for key in ("visibility_version", "source_visibility_version", "generation"):
        data[key] = version(data[key])
    if not number:
        reviews.validate_pull(data, external=True)
    return process(request, pk, number, data, receipt)
