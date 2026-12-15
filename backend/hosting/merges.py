"""Durable merge admission and recovery. All callers hold the repository lock."""

import hashlib

from django.db import connection, transaction
from django.db.models import Q

from . import events, languages, proposal_store, receives
from .actions import events as actions_events
from .access import Principal, auth_required, digest, reauthorize
from .errors import Problem, Unavailable
from .git import GitTimeout, budget, repository_path
from .membership import log
from .models import (
    ACTIVE,
    HybridMerge,
    MergeAttempt,
    PublicationStart,
    PullLifecycle,
    SpaceRule,
    Token,
)
from .publication import Conflict
from .review_rules import effective, immediate_blockers, pinned, policy, requirements
from .spaces import journal, storage

RECOVERY = "Ask the operator to reconcile this attempt."
INTERRUPTED = "Publication was interrupted. Review the comparison and submit again."


def credential(actor):
    if token := actor.token:
        return dict(
            token_id=token.pk,
            token_scope=token.scope,
            token_digest=token.digest,
            token_repo_id=token.repo_id,
        )
    key = digest(actor.session_key)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE django_session SET merge_session_digest=%s WHERE session_key=%s",
            [key, actor.session_key],
        )
        if cursor.rowcount != 1:
            raise auth_required()
    return {"session_digest": key}


def original_actor(attempt):
    if attempt.token_id:
        token = Token(
            pk=attempt.token_id,
            digest=attempt.token_digest,
            scope=attempt.token_scope,
            repo_id=attempt.token_repo_id,
        )
        return Principal(attempt.actor, token=token)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT session_key FROM django_session WHERE merge_session_digest=%s",
            [attempt.session_digest],
        )
        row = cursor.fetchone()
    if not row or digest(row[0]) != attempt.session_digest:
        raise auth_required()
    return Principal(attempt.actor, session_key=row[0])


def eligible(repo, pull, revision, queued):
    rule = policy(repo, pull.base)
    return not any(requirements(rule, pull, revision, *effective(repo, pull, revision))) and (
        queued or not any(immediate_blockers(repo, pull, rule))
    )


def accept(repo, pull, actor, revision, empty, method, queued):
    if repo.mode_record.mode == "hybrid":
        journal.public_clear(repo)
        if not SpaceRule.objects.filter(
            pull=pull, space__repo=repo, base=pull.base, review=pull.head
        ).exists():
            raise Problem(409, "policy_conflict", "Hybrid merges require a managed public review.")
    if (
        empty
        or pull.mergeattempt_set.filter(status__in=ACTIVE).exists()
        or not eligible(repo, pull, revision, queued)
    ):
        raise Problem(409, "merge_blocked", "Refresh the review and resolve the blockers.")
    return MergeAttempt.objects.create(
        **pinned(pull, revision),
        actor=actor.user,
        method=method,
        queued=queued,
        target_ref="refs/heads/" + pull.base,
        source_ref=proposal_store.source_ref(pull),
        **credential(actor),
    )


def transition(attempt, status, reason=None):
    attempt.status = status
    attempt.reason = reason
    attempt.save(update_fields=["status", "reason"])


def cancel(attempt):
    if attempt.status != "waiting":
        raise Problem(409, "attempt_finished", "This attempt is no longer waiting.")
    transition(attempt, "cancelled", "A writer cancelled the attempt.")


def resolve(work, attempt):
    try:
        if work.repo.mode_record.mode == "hybrid":
            evidence = HybridMerge.objects.filter(attempt=attempt).first()
            if not evidence or hashlib.sha256(evidence.pack).hexdigest() != evidence.digest:
                raise Unavailable("Hybrid merge evidence")
            with budget(work.deadline, (work.fd,)):
                storage.unpack(repository_path(work.repo), evidence.pack)
            work.verify_commit(attempt)
            if work.ref(attempt.target_ref) == attempt.base_oid:
                work.publish(attempt)
        outcome = work.outcome(attempt)
    except GitTimeout:
        # Keep the durable intent. A fresh lock holder can retry verification
        # without running update-ref a second time.
        return
    except (Problem, OSError):
        outcome = "recovery_required"
    with transaction.atomic():
        if outcome == "merged":
            receives.observe(work.repo, "merge", attempt.publicationstart.started)
            languages.invalidate(work.repo)
            transition(attempt, "merged")
            events.merged(attempt)
            actions_events.capture_sql_event(
                work.repo,
                "pull_request",
                "closed",
                f"merge:{attempt.pk}",
                occurrence=0,
                actor=attempt.actor,
                occurred_at=attempt.publicationstart.started,
                ref=attempt.target_ref,
                before_oid=attempt.base_oid,
                after_oid=attempt.candidate_oid,
                peeled_commit=attempt.candidate_oid,
                pull_number=attempt.pull.number,
                pull_generation=attempt.generation,
                base_oid=attempt.base_oid,
                head_oid=attempt.head_oid,
                payload={"number": attempt.pull.number, "merged": True, "method": attempt.method},
            )
            actions_events.capture_sql_event(
                work.repo,
                "push",
                "updated",
                f"merge:{attempt.pk}",
                occurrence=1,
                actor=attempt.actor,
                occurred_at=attempt.publicationstart.started,
                ref=attempt.target_ref,
                before_oid=attempt.base_oid,
                after_oid=attempt.candidate_oid,
                peeled_commit=attempt.candidate_oid,
                payload={"origin": "pull_merge", "pull_number": attempt.pull.number},
            )
            log(
                work.repo,
                attempt.actor,
                "Merge pull request",
                f"#{attempt.pull.number} ({attempt.method}, attempt {attempt.pk}, {attempt.candidate_oid})",
            )
        elif outcome == "failed":
            transition(attempt, "failed", INTERRUPTED)
        else:
            transition(attempt, "recovery_required", RECOVERY)
        if outcome in ("merged", "failed"):
            PublicationStart.objects.filter(attempt=attempt).delete()
            if work.repo.mode_record.mode == "hybrid":
                HybridMerge.objects.filter(attempt=attempt).delete()
    if outcome == "merged":
        languages.refresh(work.repo, work=work)


def reconcile(work, *, operator=False):
    if work.repo.mode_record.mode == "hybrid":
        journal.public_clear(work.repo)
    receives.reconcile(work)
    proposal_store.recover(work)
    rows = (
        MergeAttempt.objects.filter(pull__repo=work.repo)
        .filter(
            Q(status__in=["publishing", "recovery_required"]) | Q(status="waiting", queued=False)
        )
        .select_related("actor", "pull")
        .order_by("pk")
    )
    attempts = list(rows)
    for attempt in attempts:
        if attempt.status == "waiting":
            transition(attempt, "failed", INTERRUPTED)
        elif operator or attempt.status == "publishing":
            resolve(work, attempt)
    return attempts


def ensure_resolved(work):
    for row in reconcile(work):
        if row.status == "recovery_required":
            raise Problem(
                503,
                "recovery_required",
                f"Ask the operator to reconcile repository {work.repo.pk}, attempt {row.pk}.",
            )
        if row.status == "publishing":
            raise Unavailable("Verifying publication")


def authorize(work, attempt, revision=None):
    try:
        repo = reauthorize(original_actor(attempt), work.repo, "can_push")
    except Problem:
        transition(
            attempt, "blocked", "The original credential or write access is no longer valid."
        )
        return False
    lifecycle = PullLifecycle.objects.select_related("pull").get(pull_id=attempt.pull_id)
    if (
        lifecycle.state != "open"
        or lifecycle.generation != attempt.generation
        or (revision and not eligible(repo, lifecycle.pull, revision, attempt.queued))
    ):
        transition(attempt, "blocked", "Review the current state, decisions and required checks.")
        return False
    return True


def dispatch(work, attempt):
    with transaction.atomic():
        if not authorize(work, attempt):
            return
    try:
        revision = work.comparison(attempt.pull)
        if (
            not revision
            or revision["base_oid"] != attempt.base_oid
            or revision["head_oid"] != attempt.head_oid
        ):
            transition(
                attempt, "stale", "A branch moved or disappeared. Review the new comparison."
            )
            return
        with transaction.atomic():
            if not authorize(work, attempt, revision):
                return
        body = None
        if work.repo.mode_record.mode == "hybrid":
            rule = SpaceRule.objects.filter(pull=attempt.pull).first()
            if not rule:
                raise Unavailable("Missing managed review")
            body = journal.merge_pack(work, attempt, revision, rule=rule)
        else:
            work.prepare(attempt, revision)
    except Conflict:
        transition(attempt, "conflict", "Resolve the merge conflict and review the new comparison.")
        return
    except (Problem, OSError):
        transition(
            attempt,
            "failed",
            "Cannot prepare a verified change. Review the comparison and submit again.",
        )
        return
    with transaction.atomic():
        if not authorize(work, attempt, revision):
            return
        if body is not None:
            journal.public_clear(work.repo)
            HybridMerge.objects.create(
                attempt=attempt, pack=body, digest=hashlib.sha256(body).hexdigest()
            )
        PublicationStart.objects.create(attempt=attempt)
        attempt.status = "publishing"
        attempt.save(update_fields=["status", "candidate_oid", "tree_oid"])
    if body is not None:
        resolve(work, attempt)
        return
    try:
        work.publish(attempt)
    except (Problem, OSError):
        # A failed process or missing acknowledgement says nothing about
        # which refs Git committed. Apply the same proof as on restart.
        pass
    resolve(work, attempt)
