"""Owner decisions for one private source commit and one immutable workflow policy."""

import re

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from ..access import accessible, reauthorize
from ..api import positive
from ..collaboration import record, replay
from ..errors import Problem, invalid, missing
from ..git import GitFailure
from ..membership import log
from ..models import ActionPolicy, ActionSourceApproval, Grant, Repository, TeamMember
from ..publication import OID, locked
from . import definitions

PINS = ("policy", "source_commit", "workflow_commit", "fingerprint")


def changed():
    return Problem(409, "actions_source_changed", "Refresh the private source approval.")


def _private():
    return Repository.objects.filter(
        ready=True,
        visibility="private",
        mode_record__mode="private",
        mode_record__move__isnull=True,
        owner__is_active=True,
    )


def _current():
    later = ActionPolicy.objects.filter(
        repo_id=OuterRef("consumer_repo_id"),
        path=OuterRef("policy__path"),
        version__gt=OuterRef("policy__version"),
    )
    direct = Grant.objects.filter(
        repo_id=OuterRef("consumer_repo_id"), user_id=OuterRef("source_owner_id")
    )
    team = TeamMember.objects.filter(
        team__repo_id=OuterRef("consumer_repo_id"), user_id=OuterRef("source_owner_id")
    )
    return ActionSourceApproval.objects.filter(
        ~Exists(later),
        Exists(_private().filter(pk=OuterRef("source_repo_id"))),
        Exists(_private().filter(pk=OuterRef("consumer_repo_id"))),
        Q(source_owner=F("consumer_owner")) | Exists(direct) | Exists(team),
        revoked_at__isnull=True,
        source_repo__owner=F("source_owner"),
        consumer_repo__owner=F("consumer_owner"),
        source_repo__visibility_version=F("source_visibility_version"),
        consumer_repo__visibility_version=F("consumer_visibility_version"),
        source_repo__mode_record__version=F("source_mode_version"),
        consumer_repo__mode_record__version=F("consumer_mode_version"),
        policy__enabled=True,
    )


def matching_agreement(consumer_id, policy_id, source_id, commit):
    return (
        _accepted()
        .filter(
            consumer_repo_id=consumer_id,
            policy_id=policy_id,
            source_repo_id=source_id,
            source_commit=commit,
        )
        .order_by("-pk")
        .first()
    )


def current_agreement(approval_id):
    """Return fresh accepted consent or None. Call within the job authority snapshot."""
    return _accepted().filter(pk=approval_id).first()


def _accepted():
    return (
        _current()
        .filter(accepted_at__isnull=False)
        .select_related(
            "source_repo__mode_record", "consumer_repo__mode_record", "policy__definition"
        )
    )


def history(repo):
    return (
        ActionSourceApproval.objects.filter(Q(source_repo=repo) | Q(consumer_repo=repo))
        .annotate(
            workflow_commit=F("policy__definition__source_commit"),
            path=F("policy__path"),
            fingerprint=F("policy__approval_fingerprint"),
        )
        .annotate(current=Exists(_current().filter(pk=OuterRef("pk"))))
    )


def serialize(row):
    if row.revoked_at:
        status = "revoked"
    elif not row.current:
        status = "stale"
    else:
        status = "accepted" if row.accepted_at else "pending"
    return {
        "id": row.pk,
        "source_repo": row.source_repo_id,
        "consumer_repo": row.consumer_repo_id,
        "source_owner": row.source_owner_id,
        "consumer_owner": row.consumer_owner_id,
        "source_visibility_version": row.source_visibility_version,
        "consumer_visibility_version": row.consumer_visibility_version,
        "source_mode_version": row.source_mode_version,
        "consumer_mode_version": row.consumer_mode_version,
        "source_commit": row.source_commit,
        "policy": row.policy_id,
        "path": row.path,
        "workflow_commit": row.workflow_commit,
        "fingerprint": row.fingerprint,
        "status": status,
        "offered_at": row.offered_at,
        "accepted_at": row.accepted_at,
        "revoked_at": row.revoked_at,
        "revoked_by": row.revoked_by_id,
        "revoked_from": row.revoked_from_id,
    }


def _validate(data):
    if not (
        re.fullmatch(OID, data["source_commit"])
        and re.fullmatch(OID, data["workflow_commit"])
        and re.fullmatch("[0-9a-f]{64}", data["fingerprint"])
    ):
        raise invalid("Expected full lowercase commit IDs and approval fingerprint.")
    return positive(data["policy"])


def _binding(repo, actor, data):
    policy_id = _validate(data)
    consumer_id = positive(data["consumer_repo"])
    if repo.pk == consumer_id:
        raise invalid("Choose a different consuming repository.")
    consumer = (
        _private()
        .filter(pk=consumer_id, pk__in=accessible(actor))
        .select_related("mode_record")
        .first()
    )
    if not consumer:
        raise missing()
    if repo.visibility != "private" or repo.mode_record.mode != "private":
        raise changed()
    policy = definitions.lookup(consumer, policy_id)
    if (
        not policy.enabled
        or policy.definition.source_commit != data["workflow_commit"]
        or policy.approval_fingerprint != data["fingerprint"]
        or definitions.latest_for_path(consumer, policy.path).pk != policy.pk
    ):
        raise definitions.policy_changed()
    return dict(
        source_repo=repo,
        consumer_repo=consumer,
        source_owner_id=repo.owner_id,
        consumer_owner_id=consumer.owner_id,
        source_visibility_version=repo.visibility_version,
        consumer_visibility_version=consumer.visibility_version,
        source_mode_version=repo.mode_record.version,
        consumer_mode_version=consumer.mode_record.version,
        source_commit=data["source_commit"],
        policy=policy,
    )


def _check_commit(work, oid):
    try:
        if work.run("cat-file", "-t", oid) == b"commit\n" and work.run(
            "for-each-ref",
            "--count=1",
            "--format=%(objectname)",
            f"--contains={oid}",
            "--",
            "refs/heads",
            "refs/tags",
        ):
            return
    except GitFailure:
        pass
    raise invalid("Choose an exact source commit reachable from a branch or tag.")


def offer(repo, actor, attempt, data):
    with transaction.atomic():
        source = reauthorize(actor, repo, "can_administer")
        if saved := replay(attempt):
            return saved
        binding = _binding(source, actor, data)
    with locked(source) as work:
        failure = None
        try:
            _check_commit(work, data["source_commit"])
        except Problem as error:
            failure = error
        with transaction.atomic():
            source = reauthorize(actor, repo, "can_administer")
            return record(attempt, _offer, source, actor, data, binding, failure)


def _offer(repo, actor, data, binding, failure):
    if _binding(repo, actor, data) != binding:
        raise changed()
    if failure:
        raise failure
    row = ActionSourceApproval.objects.create(**binding)
    log(repo, actor.user, "Offer Actions source", str(row.pk))
    return serialize(history(repo).get(pk=row.pk))


def accept(repo, actor, approval_id, data):
    policy_id = _validate(data)
    source_id = positive(data["source_repo"])
    row = history(repo).filter(pk=approval_id, consumer_repo=repo).first()
    if not row:
        raise missing()
    if (
        not row.current
        or row.accepted_at
        or row.source_repo_id != source_id
        or row.policy_id != policy_id
        or row.source_commit != data["source_commit"]
        or row.workflow_commit != data["workflow_commit"]
        or row.fingerprint != data["fingerprint"]
    ):
        raise changed()
    row.accepted_at = timezone.now()
    row.save(update_fields=["accepted_at"])
    log(repo, actor.user, "Accept Actions source", str(row.pk))
    return serialize(row)


def revoke(repo, actor, approval_id):
    row = history(repo).filter(pk=approval_id).first()
    if not row:
        raise missing()
    if row.revoked_at:
        raise changed()
    row.revoked_at = timezone.now()
    row.revoked_from = repo
    row.revoked_by = actor.user
    row.save(update_fields=["revoked_at", "revoked_from", "revoked_by"])
    log(repo, actor.user, "Revoke Actions source", str(row.pk))
    return serialize(row)
