"""An irrevocable receive decision precedes all writes into a served store."""

import hashlib
import time

from django.db import transaction
from django.db.models import Max, Q

from .. import languages, receives
from ..actions import events as actions_events
from ..actions import sources as actions_sources
from ..errors import Unavailable
from ..git import HTTP_TIMEOUT, repository_path
from ..models import GatewayUpdate, PrivateCommit, Receipt
from ..publication import Publication
from . import access, policy, storage


class Preparation(Publication):
    def __init__(self, path, fd):
        super().__init__(None, fd)
        self.path = path
        self.deadline = time.monotonic() + HTTP_TIMEOUT

    def run(self, *args, env=None, **options):
        return storage.run(
            self.path, *args, env=env, deadline=self.deadline, pass_fds=(self.fd,), **options
        )


def merge_pack(work, attempt, revision, *, rule=None):
    with storage.stage(work.fd) as stage:
        storage.stage_refs(
            repository_path(work.repo),
            stage,
            {"refs/heads/base": attempt.base_oid, "refs/heads/head": attempt.head_oid},
        )
        Preparation(stage, work.fd).prepare(attempt, revision)
        merged = policy.tree(stage, attempt.candidate_oid)
        if rule:
            base = policy.tree(stage, attempt.base_oid)
            head = policy.tree(stage, attempt.head_oid)
            if any(
                not policy.matches(key, rule.paths) for key in policy.changed(base, merged)
            ) or policy.selected(merged, rule.paths) != policy.selected(head, rule.paths):
                raise policy.conflict("The public merge would change the approved projection.")
        return storage.pack(stage, [attempt.candidate_oid], [attempt.base_oid, attempt.head_oid])


def public_clear(repo):
    if repo.gatewayupdate_set.filter(
        Q(state__in=["authorized", "installed"]) | Q(space=None, state="receiving")
    ).exists():
        raise Unavailable("Pending public update")


def record(
    repo,
    space,
    user,
    credential,
    branch,
    old,
    new,
    body,
    commits,
    *,
    rule=None,
    merge=None,
    submission=None,
):
    rows = GatewayUpdate.objects.filter(repo=repo, space=space)
    if space:
        access.settled(space)
    else:
        public_clear(repo)
    known = PrivateCommit.objects.filter(pk__in=commits)
    if space:
        known = known.exclude(space=space)
    if known.exists():
        raise policy.conflict("History cannot be admitted.")
    if space:
        PrivateCommit.objects.bulk_create(
            [PrivateCommit(oid=oid, space=space) for oid in commits], ignore_conflicts=True
        )
    sequence = (rows.aggregate(last=Max("sequence"))["last"] or 0) + 1
    return GatewayUpdate.objects.create(
        repo=repo,
        space=space,
        actor=user,
        credential=credential,
        branch=branch,
        old=old or "",
        oid=new,
        digest=hashlib.sha256(body).hexdigest(),
        pack=body,
        version=space.version if space else repo.mode_record.version,
        mode_version=repo.mode_record.version,
        state="receiving",
        rule=rule,
        sequence=sequence,
        merge=merge,
        submission=submission,
    )


def finish(update):
    repo = update.repo
    destination = update.space or repo
    storage.install(
        repository_path(destination),
        update.branch,
        update.old or None,
        update.oid,
        update.pack,
        update.digest,
    )
    with transaction.atomic():
        if update.merge_id:
            pull = update.merge
            pull.state = "merged"
            pull.save(update_fields=["state"])
            Receipt.objects.create(author=update.actor, **update.submission, response={"ok": True})
            access.audit(
                update.space, update.actor, "Merge", f"Merged private pull request {pull.number}."
            )
        if not update.space_id:
            receives.observe(repo, "push", update.created_at)
            actions_events.capture_sql_event(
                repo,
                "push",
                "updated" if update.old else "created",
                f"hybrid_direct:{update.pk}",
                actor=update.actor,
                occurred_at=update.created_at,
                ref=f"refs/heads/{update.branch}",
                before_oid=update.old or actions_sources.ZERO_OID,
                after_oid=update.oid,
                peeled_commit=update.oid,
                payload={"origin": "hybrid_direct", "branch": update.branch},
            )
            languages.invalidate(repo)
            update.state = "direct"
        elif update.rule_id:
            update.state = "pending"
            update.detail = "Awaiting publication checks."
        else:
            update.state = "private"
            update.detail = "No rule."
        update.pack = None
        update.save(update_fields=["state", "detail", "pack"])
