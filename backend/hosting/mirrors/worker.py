"""One bounded scan. A committed attempt separates planning from publication."""

import http.client
import time
from contextlib import contextmanager
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .. import membership, merges, receives
from ..actions import events as actions_events
from ..errors import Limit, Problem
from ..git import budget, repository_path
from ..management.locks import exclusive
from ..models import Mirror, PendingReceive
from ..publication import locked
from ..receiver import remaining
from ..spaces import storage
from . import connections, objects, refs, transport
from .refs import Stop

SECONDS = 120
BUSY = ("checking", "syncing")
QUEUED = ("preview_queued", "sync_queued")
FAILURES = (Stop, Problem, OSError, ValueError, http.client.HTTPException)


def rows():
    return Mirror.objects.select_related("repo__owner", "repo__mode_record", "owner")


def save(link):
    link.version += 1
    link.save()


def complete(link, result, *, changes=(), plan=None, attempt=None):
    now = timezone.now()
    if attempt:
        attempt.finished_at = now
        attempt.outcome = result
        attempt.save(update_fields=["finished_at", "outcome"])
        old = link.attempts.order_by("-pk").values_list("pk", flat=True)[20:]
        link.attempts.filter(pk__in=list(old)).delete()
    if plan is not None:
        changes = plan["changes"]
        if result in ("synced", "unchanged", "verified"):
            link.baseline = plan["after"]
    link.total = len(changes)
    link.changes = changes[:25]
    link.result = result
    link.checked_at = now
    link.next_at = None
    link.first_sync = False
    link.review = None
    if result in ("synced", "unchanged"):
        link.state = "active"
        if link.interval:
            link.next_at = now + timedelta(seconds=link.interval)
    else:
        link.approval = ""
        link.state = "paused"
        if result == "preview":
            link.state = "review"
            link.review = plan
    save(link)
    action = "Disarm mirror" if result == "restored" else "Resolve mirror"
    membership.log(link.repo, None, action, f"{link.pk} {result}")


def endpoint(link):
    current = rows().get(pk=link.pk)
    if current.version != link.version or refs.authority(current) != refs.authority(link):
        raise Stop("unavailable")
    target = connections.resolve(current)
    if target is None:
        raise Stop("unavailable")
    return target


@contextmanager
def writer(link, deadline):
    with locked(link.repo, deadline=deadline) as work, budget(deadline, (work.fd,)):
        work.deadline = deadline
        endpoint(link)
        merges.ensure_resolved(work)
        yield work


def protections(link):
    if link.direction != "pull":
        return set()
    return {
        refs.HEADS + name
        for name in link.repo.mergepolicy_set.filter(protected=True).values_list(
            "branch", flat=True
        )
    }


def admit(link, plan, deadline):
    preview = link.state == "checking" or link.first_sync and refs.digest(plan) != link.approval
    mutation = not preview and bool(plan["changes"])
    baseline = receives.snapshot(link.repo) if mutation and link.direction == "pull" else None
    actions_capture = (
        actions_events.begin_receive(link.repo, actor=link.repo.owner, origin="mirror_pull")
        if mutation and link.direction == "pull"
        else None
    )
    with transaction.atomic():
        endpoint(link)
        remaining(deadline)
        protected = protections(link)
        if any(c["ref"] in protected for c in plan["changes"]):
            raise Stop("protected", plan["changes"])
        if not mutation:
            complete(link, "preview" if preview else "unchanged", plan=plan)
            return None
        if baseline is not None:
            PendingReceive.objects.create(repo=link.repo, baseline=baseline)
            actions_events.persist_pending_receive(link.repo, actions_capture)
        return link.attempts.create(version=link.version, plan=plan, approval=link.approval)


def classify(plan, tips):
    actual = {name: tips.get(name) for name in plan["after"]}
    if actual == plan["after"]:
        return "verified"
    if actual == plan["before"]:
        return "interrupted"
    return "uncertain"


def verify_local(repo, plan, tips, deadline):
    actual = {name: tips[name] for name in plan["after"] if name in tips}
    if actual:
        with storage.stage(deadline=deadline) as stage:
            objects.stage(stage, actual, objects.snapshot_pack(repository_path(repo), actual))


def local_outcome(work, plan, deadline):
    receives.reconcile(work, mirror=True)
    tips, _ = objects.snapshot(work.repo)
    verify_local(work.repo, plan, tips, deadline)
    return classify(plan, tips)


def remote_outcome(peer, plan):
    tips = peer.listing(transport.RECEIVE).tips
    actual = {name: tips[name] for name in plan["after"] if name in tips}
    advertised = peer.listing().tips
    if any(advertised.get(name) != tips.get(name) for name in plan["after"]):
        return "uncertain"
    if actual:
        with storage.stage(deadline=peer.deadline) as stage:
            objects.stage(stage, actual, peer.fetch(actual))
    return classify(plan, tips)


def resolve(link, attempt, outcome, *, ack=False):
    with transaction.atomic():
        if outcome == "verified" and ack:
            outcome = "synced"
        if not ack:
            try:
                endpoint(link)
            except Stop:
                outcome = "uncertain"
        complete(link, outcome, plan=attempt.plan, attempt=attempt)


def recover(link, deadline):
    attempt = link.attempts.filter(outcome="pending").first()
    if not attempt:
        with transaction.atomic():
            complete(link, "interrupted")
        return
    plan = attempt.plan
    if link.direction == "pull":
        with locked(link.repo, deadline=deadline) as work, budget(deadline, (work.fd,)):
            work.deadline = deadline
            try:
                outcome = local_outcome(work, plan, deadline)
            except FAILURES:
                outcome = "uncertain"
            resolve(link, attempt, outcome)
    else:
        try:
            peer = transport.Peer(lambda: endpoint(link), deadline)
            outcome = remote_outcome(peer, plan)
        except FAILURES:
            outcome = "uncertain"
        resolve(link, attempt, outcome)


def pull_bases(link, source, stage, deadline):
    # A local edit or a different branch must never be advertised to a peer.
    candidates = {
        ref: oid
        for ref, oid in (link.baseline or {}).items()
        if oid and ref in source and ref.startswith(refs.HEADS)
    }
    if not candidates:
        return []
    with writer(link, deadline):
        local, _ = objects.snapshot(link.repo)
        common = {ref: oid for ref, oid in candidates.items() if local.get(ref) == oid}
        pack = objects.snapshot_pack(repository_path(link.repo), common)
    # Seed only previously verified history, never borrow the whole object store.
    objects.stage(stage, common, pack)
    return sorted(set(common.values()))


def pull(link, peer, stage):
    listing = peer.listing()
    source = refs.selected(link, listing.tips)
    if source:
        bases = pull_bases(link, source, stage, peer.deadline)
        objects.stage(stage, source, peer.fetch(source, bases))
    # Repack from explicit tips. A peer may include extra valid objects.
    pack = objects.snapshot_pack(stage, source)
    if refs.selected(link, peer.listing().tips) != source:
        raise Stop("conflict")
    with writer(link, peer.deadline) as work:
        destination, default = objects.snapshot(link.repo)
        plan = refs.plan(
            link,
            source,
            destination,
            default,
            lambda old, new: objects.ancestor(stage, old, new),
            protections(link),
        )
        if not plan["changes"]:
            verify_local(link.repo, plan, destination, peer.deadline)
        attempt = admit(link, plan, peer.deadline)
        if not attempt:
            return
        ack = False
        try:
            objects.publish(link.repo, plan["changes"], pack)
            ack = True
        except FAILURES:
            pass
        try:
            outcome = local_outcome(work, plan, peer.deadline)
        except FAILURES:
            outcome = "uncertain"
        resolve(link, attempt, outcome, ack=ack)


def push(link, peer, stage):
    with writer(link, peer.deadline):
        source = refs.selected(link, objects.snapshot(link.repo)[0])
        pack = objects.snapshot_pack(repository_path(link.repo), source)
    objects.stage(stage, source, pack)
    upload = peer.listing()
    receive = peer.listing(transport.RECEIVE)
    if link.policy == "exact" and link.baseline is None and upload.tips:
        raise Stop("not_empty")
    plan = refs.plan(
        link,
        source,
        receive.tips,
        upload.default,
        lambda old, new: objects.ancestor(stage, old, new),
        set(),
    )
    changes = plan["changes"]
    if any(upload.tips.get(name) != receive.tips.get(name) for name in plan["before"]):
        raise Stop("conflict")
    transport.check_push(receive, changes)
    # Only an advance proves the old destination tip is in our staged history.
    common = {
        change["before"]
        for change in changes
        if change["action"] == "advance"
        and (link.baseline or {}).get(change["ref"]) == change["before"]
    }
    updated = {change["after"] for change in changes if change["after"]}
    if updated and (common or updated != set(source.values())):
        pack = storage.pack(stage, sorted(updated), exclude=sorted(common))
    if not changes and source:
        with storage.stage(deadline=peer.deadline) as verify:
            objects.stage(verify, source, peer.fetch(source))
    with writer(link, peer.deadline):
        if source != refs.selected(link, objects.snapshot(link.repo)[0]):
            raise Stop("conflict")
        attempt = admit(link, plan, peer.deadline)
    if not attempt:
        return
    peer.admitted = True
    ack = False
    try:
        ack = peer.push(changes, pack if updated else b"")
    except FAILURES:
        pass
    try:
        outcome = remote_outcome(peer, plan)
    except FAILURES:
        outcome = "uncertain"
    resolve(link, attempt, outcome, ack=ack)


def due(link):
    return link.state in QUEUED or (
        link.state == "active" and link.next_at and link.next_at <= timezone.now()
    )


def trigger(link, deadline):
    if link.state != "active" or not link.on_push:
        return False
    with writer(link, deadline):
        selected = refs.selected(link, objects.snapshot(link.repo)[0])
        return selected != {k: v for k, v in link.baseline.items() if v is not None}


def process(link, deadline):
    if link.state in BUSY:
        recover(link, deadline)
        return
    try:
        if not due(link) and not trigger(link, deadline):
            return
        with transaction.atomic():
            current = rows().get(pk=link.pk)
            if current.version != link.version:
                return
            link = current
            link.state = "checking" if link.state == "preview_queued" else "syncing"
            link.next_at = None
            save(link)
        peer = transport.Peer(lambda: endpoint(link), deadline)
        with storage.stage(deadline=deadline) as stage:
            if link.direction == "pull":
                pull(link, peer, stage)
            else:
                push(link, peer, stage)
    except FAILURES as error:
        with transaction.atomic():
            current = rows().get(pk=link.pk)
            if current.version != link.version:
                return
            if current.attempts.filter(outcome="pending").exists():
                raise
            if isinstance(error, Stop):
                complete(current, error.result, changes=error.changes)
            else:
                complete(current, "limit" if isinstance(error, Limit) else "remote_error")


def scan(repo_id):
    with exclusive(repo_id, "mirror") as fd:
        pending = (
            rows()
            .filter(repo_id=repo_id)
            .filter(
                Q(state__in=BUSY + QUEUED)
                | Q(state="active", on_push=True)
                | Q(state="active", next_at__lte=timezone.now())
            )
            .order_by("pk")
        )
        links = list(pending[:8])
        for link in sorted(links, key=lambda link: link.state not in BUSY):
            deadline = time.monotonic() + SECONDS
            with budget(deadline, (fd,)):
                process(link, deadline)
            link.refresh_from_db()
            yield link.pk, link.state, link.result


def disarm(repo_id):
    with exclusive(repo_id, "mirror"), transaction.atomic():
        links = rows().filter(repo_id=repo_id).exclude(state="removed")
        for link in list(links):
            if link.state == "paused" and link.result in ("restored", "uncertain"):
                continue
            attempt = link.attempts.filter(outcome="pending").first()
            if attempt:
                complete(link, "uncertain", attempt=attempt, plan=attempt.plan)
                membership.log(link.repo, None, "Disarm mirror", str(link.pk))
            else:
                complete(link, "restored")
