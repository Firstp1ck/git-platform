"""Member-only automation API. No operator execution in the HTTP process."""

import json
import re
import secrets
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from . import admission, collaboration, credentials, merges, review_rules, workflows
from .access import authorized, digest, forbidden, permissions, reauthorize
from .accounts import confirmed
from .api import endpoint, fields, newest
from .collaboration import cursor, positive
from .errors import LIST_LIMIT, Limit, Problem, invalid, missing
from .models import FINISHED, UNFINISHED, DispatchReceipt, DispatchToken, Run, RunLog
from .publication import locked
from .reviews import get_pull


def identifier(value):
    try:
        result = UUID(value)
    except ValueError:
        raise invalid() from None
    if str(result) != value:
        raise invalid()
    return result


def dispatch_data(token):
    return dict(
        id=token.pk,
        repo_id=token.repo_id,
        workflow_id=token.workflow_id,
        issuance_id=token.issuance.identifier,
    )


@endpoint("GET", "POST", atomic_read=True)
def tokens(request):
    actor = request.principal
    if actor.scoped:
        raise forbidden()
    rows = actor.user.dispatchtoken_set.filter(revoked=False)
    if request.method == "GET":
        return newest(rows.select_related("issuance"), cursor(request), dispatch_data)
    data = confirmed(request, "repo_id", "workflow_id", "issuance_id")
    with transaction.atomic():
        actor.revalidate()
        repo = authorized(actor, pk=positive(data["repo_id"]), capability="can_administer")
        flow = workflows.current(repo, positive(data["workflow_id"]), "external")
        issuance = credentials.reserve_issuance(actor.user, identifier(data["issuance_id"]))
        if rows.count() >= LIST_LIMIT:
            raise Limit()
        secret = "run_" + secrets.token_urlsafe(32)
        token = DispatchToken.objects.create(
            repo=repo, user=actor.user, workflow=flow, issuance=issuance, digest=digest(secret)
        )
        return {**dispatch_data(token), "token": secret}


@endpoint("POST")
def revoke(request, token_id):
    confirmed(request)
    with transaction.atomic():
        request.principal.revalidate()
        if not request.user.dispatchtoken_set.filter(pk=positive(token_id), revoked=False).update(
            revoked=True
        ):
            raise missing()
    return {"ok": True}


def replay(receipt):
    if receipt is None:
        return None
    if isinstance(receipt, DispatchReceipt):
        saved = DispatchReceipt.objects.filter(
            token_id=receipt.token_id, request_id=receipt.request_id
        ).first()
        if saved:
            if saved.payload_digest != receipt.payload_digest:
                raise collaboration.conflict()
            return {"id": saved.run_id}
        return None
    return collaboration.replay(receipt)


def write(request, repo, keys, prepare, *, owner=False, validate=False, dispatch=False):
    """Prepare Git inputs between two authorized SQL snapshots under the same writer lock."""
    actor = request.principal
    capability = "can_administer" if owner else "can_push"
    if request.META.get("QUERY_STRING"):
        raise invalid()
    receipt = None
    if validate:
        data = fields(request, *keys)
    else:
        data = fields(request, "request_id", *keys)
        key = identifier(data["request_id"])
        receipt, data = collaboration.make_submission(request, data)
        if dispatch:
            kind = "external" if actor.external else "manual"
            fingerprint = digest(json.dumps([kind, request.path_info, data], sort_keys=True))
            if actor.external:
                receipt = DispatchReceipt(
                    token=actor.token, request_id=key, payload_digest=fingerprint
                )
            else:
                receipt.payload_digest = fingerprint
    with locked(repo) as work:
        with transaction.atomic():
            snapshot = reauthorize(actor, repo, capability)
            saved = replay(receipt)
        if saved:
            merges.reconcile(work)
            with transaction.atomic():
                reauthorize(actor, repo, capability)
            return saved
        failure = None
        try:
            if not validate:
                merges.ensure_resolved(work)
            commit = prepare(work, data)
        except Problem as error:
            failure = error
        with transaction.atomic():
            current = reauthorize(actor, repo, capability)
            if saved := replay(receipt):
                return saved
            admission.visibility(current, snapshot)
            if failure:
                raise failure
            result = commit(current)
            if receipt:
                if actor.external:
                    receipt.run_id = result["id"]
                else:
                    receipt.response = result
                receipt.save(force_insert=True)
            return result


def describe(request, repo, row):
    actor = request.principal
    return workflows.serialize(row, private=not actor.scoped and actor.user.pk == repo.owner_id)


@endpoint("GET", "POST", member=True, post="can_administer", atomic_read=True)
def definitions(request, repo):
    if request.method == "GET":
        fields(request)
        return {
            "items": [
                describe(request, repo, row) for row in workflows.latest(repo).order_by("name")
            ]
        }
    return publication(request, repo, False)


@endpoint("POST", admin=True)
def validate(request, repo):
    return publication(request, repo, True)


def publication(request, repo, validate):
    def prepare(work, data):
        definition = workflows.parse(data["definition"])
        work.validate_branch(definition["branch"])

        def commit(current):
            expanded = workflows.prepare(current, data["name"], data["version"], definition)
            if validate:
                return {"expanded": expanded}
            return workflows.publish(
                current,
                request.principal,
                data["name"],
                int(data["version"]) + 1,
                definition,
                expanded,
            )

        return commit

    return write(
        request, repo, ("name", "version", "definition"), prepare, owner=True, validate=validate
    )


@endpoint("GET", member=True, atomic_read=True)
def definition(request, repo, workflow_id, history=False):
    row = workflows.lookup(repo, workflow_id)
    if history:
        return newest(
            repo.workflow_set.filter(name=row.name).select_related("author"),
            cursor(request),
            lambda row: describe(request, repo, row),
        )
    fields(request)
    return describe(request, repo, row)


@endpoint("POST", admin=True)
def disable(request, repo, workflow_id):
    def commit(current):
        row = workflows.current(current, workflow_id)
        return workflows.publish(
            current,
            request.principal,
            row.name,
            row.version + 1,
            row.definition,
            row.expanded,
            False,
        )

    return write(request, repo, (), lambda work, data: commit, owner=True)


@endpoint("GET", "POST", admin=True)
def requirements(request, repo):
    if request.method == "GET":
        branch = fields(request, "branch")["branch"]
        with locked(repo) as work:
            work.validate_branch(branch)
            with transaction.atomic():
                current = reauthorize(request.principal, repo, "can_administer")
                admission.visibility(current, repo)
                rule = review_rules.policy(current, branch)
                return dict(branch=branch, version=rule.version, workflows=workflows.required(rule))

    def prepare(work, data):
        work.validate_branch(data["branch"])
        return lambda current: workflows.require(
            review_rules.policy(current, data["branch"]), request.user, data
        )

    return write(request, repo, ("branch", "version", "workflows"), prepare, owner=True)


@endpoint("GET", member=True)
def checks(request, repo, number):
    fields(request)
    with locked(repo) as work:
        with transaction.atomic():
            snapshot = reauthorize(request.principal, repo, None)
            member(request, snapshot)
            pull = get_pull(snapshot, number)
        failure = None
        try:
            revision = work.comparison(pull)
        except Problem as error:
            failure = error
        with transaction.atomic():
            current = reauthorize(request.principal, repo, None)
            member(request, current)
            admission.visibility(current, snapshot)
            if failure:
                raise failure
            rule = review_rules.policy(current, pull.base)
            return dict(
                generation=pull.lifecycle.generation,
                revision=revision,
                items=workflows.checks(rule, pull, revision),
            )


def member(request, repo):
    if permissions(request.principal, repo).role == "visitor":
        raise forbidden()


@endpoint("POST", post="can_push", allow_dispatch=True)
def dispatch(request, repo, workflow_id):
    return submit(request, repo, ("oid",), workflow_id=workflow_id)


@endpoint("POST", post="can_push")
def pull_run(request, repo, number):
    return submit(
        request, repo, ("workflow_id", "generation", "base_oid", "head_oid"), number=number
    )


@endpoint("POST", post="can_push")
def rerun(request, repo, run_id):
    return submit(request, repo, (), retry=run_id)


def submit(request, repo, keys, **target):
    def prepare(work, data):
        inputs = admission.inputs(work, request.principal, data, **target)

        def commit(current):
            workflows.current(current, inputs["flow"].pk, inputs["trigger"])
            return {"id": admission.admit(actor=request.principal, **inputs).pk}

        return commit

    return write(request, repo, keys, prepare, dispatch="workflow_id" in target)


@endpoint("POST", post="can_push")
def cancel(request, repo, run_id):
    def commit(current):
        admission.cancel(admission.find(current, run_id))
        return {"ok": True}

    return write(request, repo, (), lambda work, data: commit)


def run_data(row):
    return dict(
        id=row.pk,
        workflow_id=row.workflow_id,
        name=row.workflow.name,
        version=row.workflow.version,
        trigger=row.trigger,
        actor=row.actor.username,
        ref=row.ref,
        oid=row.oid,
        number=row.pull.number if row.pull else None,
        generation=row.generation,
        base_oid=row.base_oid,
        retry_of=row.retry_of_id,
        status=row.status,
        reason=row.reason,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


@endpoint("GET", member=True, atomic_read=True)
def runs(request, repo):
    filters = collaboration.optional_fields(
        request, optional=("before", "name", "trigger", "status", "ref")
    )
    before = positive(filters.pop("before")) if "before" in filters else None
    if "name" in filters:
        name = filters.pop("name")
        if not re.fullmatch(workflows.NAME, name):
            raise invalid()
        filters["workflow__name"] = name
    if (
        "trigger" in filters
        and filters["trigger"] not in workflows.TRIGGERS
        or "status" in filters
        and filters["status"] not in (*UNFINISHED, *FINISHED)
    ):
        raise invalid()
    if "ref" in filters and not 0 < len(filters["ref"].encode()) <= 4096:
        raise invalid()
    rows = Run.objects.filter(repo=repo, **filters).select_related("workflow", "actor", "pull")
    return newest(rows, before, run_data)


@endpoint("GET", member=True, atomic_read=True)
def run(request, repo, run_id, log=False):
    fields(request)
    row = admission.find(repo, run_id)
    if not log:
        return dict(run_data(row), steps=row.steps)
    expired = bool(row.finished_at and row.finished_at <= timezone.now() - admission.RETENTION)
    if row.finished_at and not expired:
        saved = RunLog.objects.filter(run=row).first()
        if saved:
            return dict(chunks=saved.chunks, truncated=saved.truncated, expired=False)
    return dict(chunks=[], truncated=False, expired=expired)
