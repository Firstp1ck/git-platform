"""Versioned API v1 endpoints for Actions manifest, policy management, M2 dispatch/runs, and supervisor channel."""

import re

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .. import admission as native_admission
from .. import automation, review_rules, workflows
from ..access import authorized, reauthorize
from ..api import endpoint, fields, json_object, newest
from ..collaboration import cursor, make_submission, positive, record, replay, submission
from ..errors import Problem, invalid, missing
from ..models import ActionEvent
from ..publication import locked
from ..reviews import get_pull
from . import (
    cache_management,
    definitions,
    deployment_requests,
    deployments,
    environments,
    events,
    forks,
    manifest,
    promotion,
    requirements,
    results,
    run_graph,
    scheduler,
    secret_store,
    source_approvals,
    validator,
    variables,
    workers,
)


@endpoint("GET", anonymous=True)
def capabilities(request):
    fields(request)
    return manifest.document()


@endpoint("GET", member=True, atomic_read=True)
def collection(request, repo):
    fields(request)
    return {
        "items": [
            definitions.serialize_policy(row, include_pins=False)
            for row in definitions.latest(repo).order_by("path")
        ]
    }


@endpoint("GET", "POST", admin=True, atomic_read=True)
def sources(request, repo):
    if request.method == "GET":
        return newest(source_approvals.history(repo), cursor(request), source_approvals.serialize)
    attempt, data = submission(request, "consumer_repo", *source_approvals.PINS)
    return source_approvals.offer(repo, request.principal, attempt, data)


@endpoint("POST", admin=True, atomic_post=True)
def source_accept(request, repo, approval_id):
    attempt, data = submission(request, "source_repo", *source_approvals.PINS)
    return record(attempt, source_approvals.accept, repo, request.principal, approval_id, data)


@endpoint("POST", admin=True, atomic_post=True)
def source_revoke(request, repo, approval_id):
    attempt, _ = submission(request)
    return record(attempt, source_approvals.revoke, repo, request.principal, approval_id)


@endpoint("POST", admin=True)
def validate(request, repo):
    def prepare(work, data):
        validated = validator.validate_at_commit(work, data["ref"], data["path"])
        return lambda current: definitions.build_preview(current, validated)

    return automation.write(
        request, repo, ("path", "ref"), prepare, owner=True, validate=True
    )


@endpoint("POST", admin=True)
def approve(request, repo):
    def prepare(work, data):
        expected_version = definitions.parse_version(data["version"])
        validated = validator.validate_at_commit(work, data["ref"], data["path"])
        return lambda current: definitions.approve(
            current, request.principal, expected_version, validated
        )

    return automation.write(
        request, repo, ("path", "ref", "version"), prepare, owner=True
    )


@endpoint("GET", member=True, atomic_read=True)
def detail(request, repo, policy_id, history=False):
    row = definitions.lookup(repo, policy_id)
    if history:
        return newest(
            definitions.history(repo, row.path),
            cursor(request),
            lambda item: definitions.serialize_policy(item, include_pins=True),
        )
    fields(request)
    return definitions.serialize_policy(row, include_pins=True)


@endpoint("POST", admin=True)
def disable(request, repo, policy_id):
    return automation.write(
        request,
        repo,
        (),
        lambda _work, _data: lambda current: definitions.disable(
            current, request.principal, policy_id
        ),
        owner=True,
    )


@endpoint("POST", post="can_push")
def dispatch(request, repo, policy_id):
    """Manually dispatch an approved workflow_dispatch policy with typed inputs and Receipt replay."""
    if request.META.get("QUERY_STRING"):
        raise invalid()
    raw = json_object(request)
    if set(raw) != {"request_id", "ref", "inputs"}:
        raise invalid()
    if not isinstance(raw["request_id"], str) or not isinstance(raw["ref"], str):
        raise invalid()
    if not isinstance(raw["inputs"], dict):
        raise invalid("Expected a JSON object for inputs.")
    attempt, data = make_submission(request, dict(raw))

    with locked(repo) as work:
        with transaction.atomic():
            request.principal.revalidate()
            snapshot = authorized(request.principal, pk=repo.pk, capability="can_push")
            if saved := replay(attempt):
                return saved
            policy = definitions.lookup(snapshot, policy_id)
            policy_path = policy.path
        validated = validator.validate_at_commit(work, data["ref"], policy_path)
        with transaction.atomic():
            request.principal.revalidate()
            current = authorized(request.principal, pk=repo.pk, capability="can_push")
            native_admission.visibility(current, snapshot)
            result = record(
                attempt,
                scheduler.dispatch,
                current,
                request.principal,
                policy_id,
                validated,
                data["inputs"],
                str(attempt.request_id),
            )
    scheduler.advance_after_commit(result)
    return result


@endpoint("GET", member=True, atomic_read=True)
def runs(request, repo):
    return newest(
        scheduler.list_runs(repo),
        cursor(request),
        scheduler.serialize_run,
    )


@endpoint("GET", member=True, atomic_read=True)
def run_detail(request, repo, run_id):
    fields(request)
    return scheduler.serialize_run(scheduler.lookup_run(repo, run_id))


@endpoint("GET", member=True, atomic_read=True)
def run_dependencies(request, repo, run_id):
    fields(request)
    return run_graph.serialize(scheduler.lookup_run(repo, run_id))


@endpoint("GET", member=True, atomic_read=True)
def run_logs(request, repo, run_id):
    selected = fields(request, *(["job"] if "job" in request.GET else []))
    job_pk = None
    if "job" in selected:
        if not re.fullmatch(r"[1-9][0-9]{0,17}", selected["job"]):
            raise invalid("job must be a job id from the run detail.")
        job_pk = int(selected["job"])
    return scheduler.read_run_logs(repo, run_id, job_pk=job_pk)


def _write_then_advance(request, operation, repo, run_id, submitted=None, **options):
    # The endpoint's atomic_post would keep the transaction open across the evaluator, so the
    # write commits here first and the graph advances afterwards.
    attempt, _data = submitted or submission(request)
    with transaction.atomic():
        if request.principal.user is not None:
            request.principal.revalidate()
        # cancel_run and rerun authorize the repository again inside this transaction.
        result = record(attempt, operation, repo, request.principal, run_id, **options)
    scheduler.advance_after_commit(result)
    return result


def _rerun_body(request):
    """Parse `{request_id}` plus at most one of `jobs` (graph keys) or `failed: true`."""
    if request.META.get("QUERY_STRING"):
        raise invalid()
    raw = json_object(request)
    if "request_id" not in raw or not set(raw) <= {"request_id", "jobs", "failed"}:
        raise invalid()
    if "jobs" in raw and "failed" in raw:
        raise invalid("Send either jobs or failed, not both.")
    if not isinstance(raw["request_id"], str):
        raise invalid()
    options = {}
    if "failed" in raw:
        if raw["failed"] is not True:
            raise invalid("failed must be true.")
        options["failed"] = True
    if "jobs" in raw:
        jobs = raw["jobs"]
        if (
            not isinstance(jobs, list)
            or not 1 <= len(jobs) <= 256
            or len(set(map(repr, jobs))) != len(jobs)
            or not all(isinstance(j, str) and 0 < len(j) <= 128 and "\0" not in j for j in jobs)
            or any(re.search(r"[\ud800-\udfff]", j) for j in jobs)
        ):
            raise invalid("jobs must be 1 to 256 distinct job keys from the run detail.")
        options["jobs"] = sorted(jobs)
    return make_submission(request, dict(raw)), options


@endpoint("POST", post="can_push")
def run_cancel(request, repo, run_id):
    return _write_then_advance(request, scheduler.cancel_run, repo, run_id)


@endpoint("POST", post="can_push")
def run_rerun(request, repo, run_id):
    submitted, options = _rerun_body(request)
    return _write_then_advance(request, scheduler.rerun, repo, run_id, submitted, **options)


@endpoint("GET", member=True, atomic_read=True)
def caches(request, repo):
    return cache_management.listing(repo, cursor(request))


@endpoint("GET", member=True, atomic_read=True)
def cache_usage(request, repo):
    fields(request)
    return cache_management.usage(repo)


@endpoint("POST", admin=True, atomic_post=True)
def cache_delete(request, repo, cache_id):
    attempt, _ = submission(request)
    return record(attempt, cache_management.delete, repo, request.user, int(cache_id))


@endpoint("GET", member=True, atomic_read=True)
def variables_list(request, repo):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return variables.listing(repo)


@endpoint("GET", "POST", post="can_administer", member=True, atomic_read=True, atomic_post=True)
def variable(request, repo, name):
    """Members read one variable's value; administrators create or replace it by version."""
    if request.method == "GET":
        if request.META.get("QUERY_STRING"):
            raise invalid()
        return variables.detail(repo, name)
    attempt, data = submission(request, "value", "version")
    return record(attempt, variables.write, repo, request.user, name, data["value"], data["version"])


@endpoint("POST", admin=True, atomic_post=True)
def variable_delete(request, repo, name):
    attempt, data = submission(request, "version")
    return record(attempt, variables.delete, repo, request.user, name, data["version"])


ENVIRONMENT_RULES = ("version", "reviewers", "wait_timer", "branch_policy", "patterns")


@endpoint("GET", member=True, atomic_read=True)
def environments_list(request, repo):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return environments.listing(repo)


@endpoint("GET", "POST", post="can_administer", member=True, atomic_read=True, atomic_post=True)
def environment(request, repo, name):
    """Members read an environment's rules; administrators create or replace them by version."""
    if request.method == "GET":
        if request.META.get("QUERY_STRING"):
            raise invalid()
        return environments.detail(repo, name)
    # `receiver` is optional so requests from older clients keep their receipts' payload digest.
    optional = ("receiver",) if "receiver" in json_object(request) else ()
    attempt, data = submission(request, *ENVIRONMENT_RULES, *optional)
    return record(
        attempt,
        environments.write,
        repo,
        request.user,
        name,
        *(data[k] for k in ENVIRONMENT_RULES),
        receiver=data.get("receiver"),
    )


@endpoint("POST", admin=True, atomic_post=True)
def environment_delete(request, repo, name):
    attempt, data = submission(request, "version")
    return record(attempt, environments.delete, repo, request.user, name, data["version"])


@endpoint("GET", member=True, atomic_read=True)
def environment_variables(request, repo, name):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return environments.variables_listing(repo, name)


@endpoint("GET", "POST", post="can_administer", member=True, atomic_read=True, atomic_post=True)
def environment_variable(request, repo, name, variable):
    """Members read one environment variable; administrators write it at the environment's version."""
    if request.method == "GET":
        if request.META.get("QUERY_STRING"):
            raise invalid()
        return environments.variable_detail(repo, name, variable)
    attempt, data = submission(request, "value", "version")
    return record(
        attempt, environments.variable_write, repo, request.user, name, variable, data["value"], data["version"]
    )


@endpoint("POST", admin=True, atomic_post=True)
def environment_variable_delete(request, repo, name, variable):
    attempt, data = submission(request, "version")
    return record(attempt, environments.variable_delete, repo, request.user, name, variable, data["version"])


def _secret_submission(request):
    """The write's receipt with the value replaced by a keyed digest, and the submitted fields.

    The keys are read first, so an unconfigured server answers 503 before anything is recorded.
    """
    if request.META.get("QUERY_STRING"):
        raise invalid()
    keys = secret_store.load_keys()
    data = fields(request, "request_id", "value", "version")
    attempt, _ = make_submission(request, secret_store.submission_digest_value(keys, data))
    return attempt, keys, data


@endpoint("GET", member=True, atomic_read=True)
def secrets_list(request, repo):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return secret_store.listing(repo)


@endpoint("POST", admin=True, atomic_post=True)
def secret(request, repo, name):
    """Administrators create or replace a secret by version; no route returns a value."""
    attempt, keys, data = _secret_submission(request)
    return record(attempt, secret_store.write, repo, request.user, keys, name, data["value"], data["version"])


@endpoint("POST", admin=True, atomic_post=True)
def secret_delete(request, repo, name):
    attempt, data = submission(request, "version")
    return record(attempt, secret_store.delete, repo, request.user, name, data["version"])


@endpoint("GET", member=True, atomic_read=True)
def environment_secrets(request, repo, name):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    return secret_store.environment_listing(repo, name)


@endpoint("POST", admin=True, atomic_post=True)
def environment_secret(request, repo, name, secret):
    """Administrators write an environment secret at the environment's version."""
    attempt, keys, data = _secret_submission(request)
    return record(
        attempt,
        secret_store.environment_write,
        repo,
        request.user,
        keys,
        name,
        secret,
        data["value"],
        data["version"],
    )


@endpoint("POST", admin=True, atomic_post=True)
def environment_secret_delete(request, repo, name, secret):
    attempt, data = submission(request, "version")
    return record(attempt, secret_store.environment_delete, repo, request.user, name, secret, data["version"])


@endpoint("GET", "POST", member=True, atomic_read=True, atomic_post=True)
def pending_deployments(request, repo, run_id):
    """Members see the run's jobs waiting for review; a listed reviewer approves or rejects them."""
    if request.method == "GET":
        if request.META.get("QUERY_STRING"):
            raise invalid()
        return environments.pending(repo, request.user, run_id)
    attempt, data = submission(request, "environments", "gates", "state", "comment")
    return record(
        attempt,
        environments.decide,
        repo,
        request.user,
        run_id,
        data["environments"],
        data["gates"],
        data["state"],
        data["comment"],
    )


@endpoint("GET", member=True, atomic_read=True)
def deployments_list(request, repo):
    selected = fields(request, *(name for name in ("before", "environment") if name in request.GET))
    before = positive(selected["before"]) if "before" in selected else None
    return deployments.listing(repo, before, selected.get("environment"))


@endpoint("GET", member=True, atomic_read=True)
def deployment_detail(request, repo, deployment_id):
    fields(request)
    return deployments.detail(repo, deployment_id)


@endpoint("POST", admin=True, atomic_post=True)
def deployment_resolve(request, repo, deployment_id):
    """Administrators settle a receiver request still unresolved after its last attempt."""
    attempt, data = submission(request, "state", "comment", "attempts")
    return record(
        attempt,
        deployment_requests.resolve,
        repo,
        request.user,
        deployment_id,
        data["state"],
        data["comment"],
        data["attempts"],
    )


@endpoint("GET", "POST", admin=True)
def required_jobs(request, repo):
    """The Actions jobs a branch rule requires; administrators replace the list."""
    if request.method == "GET":
        branch = fields(request, "branch")["branch"]
        with locked(repo) as work:
            work.validate_branch(branch)
            with transaction.atomic():
                current = reauthorize(request.principal, repo, "can_administer")
                native_admission.visibility(current, repo)
                rule = review_rules.policy(current, branch)
                return _required_jobs(rule)

    def prepare(work, data):
        work.validate_branch(data["branch"])
        if data["queue"] not in ("true", "false"):
            raise invalid()

        def apply(current):
            rule = review_rules.policy(current, data["branch"])
            requirements.require(
                rule, request.user, data["jobs"], workflows.version(data["version"]), queue=data["queue"] == "true"
            )
            return _required_jobs(rule)

        return apply

    return automation.write(request, repo, ("branch", "version", "jobs", "queue"), prepare, owner=True)


def _required_jobs(rule):
    return {
        "branch": rule.branch,
        "version": rule.version,
        "jobs": requirements.required(rule),
        "queue": requirements.queue_required(rule),
    }


@endpoint("GET", "POST", member=True, post="can_push", atomic_read=True)
def pull_fork_approvals(request, repo, number):
    """Members list a fork pull request's Actions approvals; writers approve its current revision."""
    if request.method == "GET":
        fields(request)
        return forks.listing(repo, number)

    def prepare(work, data):
        generation = positive(data["generation"])
        if not re.fullmatch(r"[0-9a-f]{40}", data["head_oid"]):
            raise invalid("Expected a 40-character lowercase hexadecimal commit ID.")
        return lambda current: forks.approve(current, request.user, number, generation, data["head_oid"])

    return automation.write(request, repo, ("generation", "head_oid"), prepare)


@endpoint("GET", member=True)
def pull_required_jobs(request, repo, number):
    """Member-only detail behind the generic `checks_required` blocker."""
    fields(request)
    with locked(repo) as work:
        with transaction.atomic():
            snapshot = reauthorize(request.principal, repo, None)
            automation.member(request, snapshot)
            pull = get_pull(snapshot, number)
        failure = None
        try:
            revision = work.comparison(pull)
        except Problem as error:
            failure = error
        with transaction.atomic():
            current = reauthorize(request.principal, repo, None)
            automation.member(request, current)
            native_admission.visibility(current, snapshot)
            if failure:
                raise failure
            rule = review_rules.policy(current, pull.base)
            candidate = requirements.active_candidate(pull) if requirements.queue_required(rule) else None
            return {
                "generation": pull.lifecycle.generation,
                "revision": revision,
                "items": requirements.checks(rule, pull, revision),
                "queue": candidate
                and {
                    "attempt_id": candidate.attempt_id,
                    "commit": candidate.candidate_oid,
                    "ref": candidate.logical_ref,
                    "items": requirements.queue_checks(rule, candidate),
                },
            }


@endpoint("GET", member=True, atomic_read=True)
def run_artifacts(request, repo, run_id):
    fields(request)
    return promotion.listing(repo, run_id)


@endpoint("GET", member=True)
def run_artifact_content(request, repo, run_id, artifact_id):
    fields(request)
    return promotion.download(request.principal, repo, run_id, artifact_id)


@endpoint("POST", post="can_push")
def run_artifact_promote(request, repo, run_id, artifact_id):
    """Copy an eligible artifact into a release. Manages its own transactions, like native
    promotion, so the bytes are read between two checked write transactions."""
    return promotion.promote(request, repo, run_id, artifact_id)


@endpoint("GET", member=True, atomic_read=True)
def repo_events(request, repo):
    return newest(
        ActionEvent.objects.filter(repo=repo).select_related("actor"),
        cursor(request),
        events.serialize_event,
    )


@endpoint("POST", post="can_push", atomic_post=True)
def repo_dispatch(request, repo):
    if request.META.get("QUERY_STRING"):
        raise invalid()
    raw = json_object(request)
    if set(raw) != {"request_id", "event_type", "client_payload"}:
        raise invalid()
    if not isinstance(raw["request_id"], str) or not isinstance(raw["event_type"], str):
        raise invalid()
    if not isinstance(raw["client_payload"], dict):
        raise invalid("Expected a JSON object for client_payload.")
    attempt, data = make_submission(request, dict(raw))
    return record(
        attempt,
        events.dispatch_repository_event,
        repo,
        request.principal,
        event_type=data["event_type"],
        client_payload=data["client_payload"],
        request_id=str(attempt.request_id),
    )


def _supervisor_post(request, required_keys):
    if request.method != "POST":
        raise missing()
    if request.META.get("QUERY_STRING"):
        raise invalid()
    supervisor = workers.authenticate_supervisor(request)
    data = json_object(request)
    if set(data) != set(required_keys):
        raise invalid()
    return supervisor, data


@csrf_exempt
def supervisor_poll(request):
    supervisor, data = _supervisor_post(
        request,
        ("machine_id", "scope_id", "image_digest", "protocol_version", "enforcement"),
    )
    return JsonResponse(
        workers.poll_and_claim(
            supervisor,
            machine_id=data["machine_id"],
            scope_id=data["scope_id"],
            image_digest=data["image_digest"],
            protocol_version=data["protocol_version"],
            enforcement=data["enforcement"],
        )
    )


supervisor_poll.methods = ("POST",)


@csrf_exempt
def supervisor_permit(request, claim_id):
    supervisor, data = _supervisor_post(request, ("message_id",))
    return JsonResponse(
        workers.issue_permit(supervisor, claim_id, message_id=data["message_id"])
    )


supervisor_permit.methods = ("POST",)


@csrf_exempt
def supervisor_heartbeat(request, claim_id):
    supervisor, data = _supervisor_post(request, ("message_id",))
    return JsonResponse(
        workers.heartbeat(supervisor, claim_id, message_id=data["message_id"])
    )


supervisor_heartbeat.methods = ("POST",)


@csrf_exempt
def supervisor_observe(request, claim_id):
    supervisor, data = _supervisor_post(
        request,
        ("sequence", "message_id", "kind", "job_digest", "machine_id", "scope_id", "payload"),
    )
    return JsonResponse(
        results.record_observation(
            supervisor,
            claim_id,
            sequence=data["sequence"],
            message_id=data["message_id"],
            kind=data["kind"],
            job_digest=data["job_digest"],
            machine_id=data["machine_id"],
            scope_id=data["scope_id"],
            payload=data["payload"],
        )
    )


supervisor_observe.methods = ("POST",)
