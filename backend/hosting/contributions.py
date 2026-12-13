"""Declared automation. Keep sponsor authority separate from moderation receipts."""

import re
from uuid import uuid4

from django.db import transaction

from . import issues, merges, reviews, workflows
from .access import Principal, authorized, digest, forbidden, permissions, reauthorize
from .api import endpoint, fields, json_object, newest, string_fields
from .collaboration import make_submission, optional_fields, positive, record, replay, submission
from .errors import Limit, Problem, invalid, missing
from .integrations import audience, check_audience
from .membership import log
from .models import CONTRIBUTION_STATES, MODES, Contribution, ContributionPolicy
from .publication import OID, locked

PINS = ("base", "head", "base_oid", "head_oid")


def current_policy(repo):
    return ContributionPolicy.objects.filter(repo=repo).first() or ContributionPolicy(repo=repo)


def check_version(policy, version):
    if policy.version != version:
        raise Problem(409, "policy_changed", "Refresh the contribution policy.")


def edit_policy(repo, user, version, mode):
    if mode not in MODES:
        raise invalid()
    row = current_policy(repo)
    check_version(row, workflows.version(version))
    if row.mode != mode:
        row.version += 1
        row.mode = mode
        row.save()
        log(repo, user, "Set contribution policy", mode)
    return {"ok": True}


@endpoint("GET", "POST", member=True, post="can_administer", atomic_read=True, atomic_post=True)
def policy(request, repo):
    if request.method == "POST":
        receipt, data = submission(request, "version", "mode")
        return record(receipt, edit_policy, repo, request.user, **data)
    fields(request)
    row = current_policy(repo)
    return dict(mode=row.mode, version=row.version, **audience(repo))


def readable(actor, repo):
    rights = permissions(actor, repo)
    rows = repo.contribution_set.select_related("sponsor")
    if rights.can_administer:
        return rows
    if not rights.can_collaborate:
        return rows.none()
    rows = rows.filter(sponsor=actor.user)
    return rows if rights.can_push else rows.filter(kind="issue")


def find(actor, repo, pk):
    row = readable(actor, repo).filter(pk=pk).first()
    if not row:
        raise missing()
    return row


def summary(row):
    return dict(
        id=row.pk,
        kind=row.kind,
        tool=row.tool,
        sponsor=row.sponsor.username,
        title=row.title,
        visibility=row.visibility,
        state=row.state,
        number=row.number,
        created_at=row.created_at,
    )


@endpoint("GET", member=True, atomic_read=True)
def detail(request, repo, contribution_id):
    fields(request)
    row = find(request.principal, repo, contribution_id)
    return dict(**summary(row), body=row.body, **{key: getattr(row, key) for key in PINS})


@endpoint("GET", atomic_read=True)
def attribution(request, repo, number, kind):
    fields(request)
    (issues.get_issue if kind == "issue" else reviews.get_pull)(repo, number)
    row = repo.contribution_set.filter(kind=kind, number=number, state="accepted").first()
    return {"tool": row.tool if row else None}


def publish(repo, row):
    if row.kind == "issue":
        row.number = issues.create(repo, row.sponsor, row.title, row.body, declared=True)["number"]
    else:
        row.number = reviews.create_pull(
            repo,
            row.sponsor,
            title=row.title,
            body=row.body,
            base=row.base,
            head=row.head,
            request_id=uuid4(),
            declared=True,
        ).number
    row.state = "accepted"
    row.save(update_fields=["number", "state"])


def validate(data):
    if not re.fullmatch(workflows.NAME, data["tool"]):
        raise invalid()
    if data["kind"] == "pull":
        reviews.validate_pull(data)
        for key in ("base", "head"):
            if (
                not data[key]
                or len(data[key].encode()) > 4096
                or not re.fullmatch(OID, data[key + "_oid"])
            ):
                raise invalid()
    else:
        issues.validate_issue(data["title"], data["body"])
    workflows.version(data["version"])


def check_source(repo, data):
    revision = reviews.comparison(repo, data["base"], data["head"], creating=True, pins=data)
    if not reviews.changes(repo, revision):
        raise invalid("The comparison has no changes.")


def check_submission(repo, data):
    check_audience(repo, data["visibility"], data["visibility_version"])
    policy = current_policy(repo)
    check_version(policy, int(data["version"]))
    if policy.mode == "decline":
        raise Problem(
            403, "automation_declined", "This repository declines automated contributions."
        )
    return policy.mode


def propose(repo, actor, data, mode):
    if mode == "hold":
        pending = repo.contribution_set.filter(state="pending")
        if pending.count() >= 100 or pending.filter(sponsor=actor.user).count() >= 10:
            raise Limit()
    if actor.token:
        credential = merges.credential(actor)
        credential["credential_digest"] = credential.pop("token_digest")
    else:
        credential = dict(credential_digest=digest(actor.user.get_session_auth_hash()))
    row = Contribution.objects.create(repo=repo, sponsor=actor.user, **credential, **data)
    if mode == "allow":
        publish(repo, row)
    return {"id": row.pk}


def submit(request, repo):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    data = json_object(request)
    keys = (
        "request_id",
        "kind",
        "tool",
        "title",
        "body",
        "visibility",
        "visibility_version",
        "version",
    )
    pull = data.get("kind") == "pull"
    if not pull and data.get("kind") != "issue":
        raise invalid()
    receipt, data = make_submission(request, string_fields(data, (*keys, *PINS) if pull else keys))
    actor = request.principal
    right = "can_push" if pull else "can_collaborate"
    with transaction.atomic():
        repo = reauthorize(actor, repo, right)
        if saved := replay(receipt):
            return saved
        validate(data)
        if not pull:
            return record(receipt, propose, repo, actor, data, check_submission(repo, data))
    with locked(repo) as work:
        merges.ensure_resolved(work)
        failure = None
        try:
            for key in ("base", "head"):
                if work.run("check-ref-format", "refs/heads/" + data[key], missing_ok=True) is None:
                    raise invalid("Expected a branch name.")
            check_submission(repo, data)
            check_source(repo, data)
        except Problem as error:
            failure = error
        with transaction.atomic():
            repo = reauthorize(actor, repo, right)
            if saved := replay(receipt):
                return saved
            if failure and failure.code == "invalid_input":
                raise failure
            mode = check_submission(repo, data)
            if failure:
                raise failure
            return record(receipt, propose, repo, actor, data, mode)


@endpoint("GET", "POST", member=True, atomic_read=True)
def submissions(request, repo):
    if request.method == "POST":
        return submit(request, repo)
    data = optional_fields(request, optional=("state", "before"))
    rows = readable(request.principal, repo)
    if "state" in data:
        if data["state"] not in CONTRIBUTION_STATES:
            raise invalid()
        rows = rows.filter(state=data["state"])
    return newest(rows, positive(data["before"]) if "before" in data else None, summary)


def stale():
    return Problem(
        409, "contribution_stale", "The proposed contribution can no longer be published."
    )


def check_sponsor(repo, row):
    if (
        not row.sponsor.is_active
        or row.visibility_version != repo.visibility_version
        or row.visibility != repo.visibility
        or current_policy(repo).mode == "decline"
    ):
        raise stale()
    right = "can_push" if row.kind == "pull" else "can_collaborate"
    if row.token_id:
        token = row.sponsor.token_set.filter(
            pk=row.token_id,
            digest=row.credential_digest,
            scope=row.token_scope,
            repo_id=row.token_repo_id,
        ).first()
        if not token:
            raise stale()
    else:
        token = None
        if digest(row.sponsor.get_session_auth_hash()) != row.credential_digest:
            raise stale()
    try:
        authorized(Principal(row.sponsor, token=token), pk=repo.pk, capability=right)
    except Problem:
        raise stale() from None


def resolve(repo, user, row, decision):
    if decision == "accept":
        publish(repo, row)
    else:
        row.state = "rejected"
        row.save(update_fields=["state"])
    log(repo, user, decision.title() + " contribution", str(row.pk))
    return {"ok": True}


@endpoint("POST")
def decide(request, repo, contribution_id):
    receipt, data = submission(request, "decision")
    decision = data["decision"]
    actor = request.principal
    accept = decision == "accept"
    if accept and not permissions(actor, repo).can_administer:
        raise forbidden()

    def inspect():
        current = reauthorize(actor, repo, "can_administer" if accept else "can_collaborate")
        row = find(actor, current, contribution_id)
        if saved := replay(receipt):
            return current, row, saved
        if decision not in ("accept", "reject"):
            raise invalid()
        if row.state != "pending":
            raise Problem(409, "contribution_decided", "Refresh the saved decision.")
        if accept:
            check_sponsor(current, row)
        return current, row, None

    with transaction.atomic():
        repo, row, saved = inspect()
        if saved:
            return saved
        if not accept or row.kind == "issue":
            return record(receipt, resolve, repo, actor.user, row, decision)
    with locked(repo) as work:
        merges.ensure_resolved(work)
        failure = None
        try:
            check_source(repo, {key: getattr(row, key) for key in PINS})
        except Problem as error:
            failure = stale() if error.status < 500 else error
        with transaction.atomic():
            repo, row, saved = inspect()
            if saved:
                return saved
            if failure:
                raise failure
            return record(receipt, resolve, repo, actor.user, row, decision)
