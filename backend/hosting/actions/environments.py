"""Protected environments for Actions jobs.

A job that names an environment waits, without a runner, until the environment's rules pass: its
deployment branch policy admits the run's ref, its wait timer has run out, and, when reviewers are
listed, one of them approved. GitHub's rules apply with stricter local defaults: an unknown
environment fails the job instead of being created, nobody approves a run they started, there is
no administrator bypass, and a pending approval expires after 30 days.

Each wait is an `ActionEnvironmentGate` bound by digest to the job row, the attempt and the
environment's revision. The claim and the launch permit recompute the binding and recheck the
approving reviewer, so a change to the environment, its reviewers or the job between approval and
launch fails the job instead of running it under rules nobody approved.

Environment variables join the `vars` context of jobs that name the environment, ahead of
repository variables. Every variable write advances the environment's version, so an approval also
covers the values; the job reads them from the snapshot of the revision its gate opened at.
"""

import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.db.models.functions import Lower
from django.utils import timezone

from .. import destinations
from ..access import forbidden, member_condition
from ..errors import Problem, invalid, missing
from ..membership import log
from ..models import (
    ACTION_DEPLOYMENT_REQUEST_HOLDING,
    ACTION_ENVIRONMENT_VARIABLE_BYTES,
    ACTION_ENVIRONMENT_VARIABLES,
    ACTION_VARIABLE_VALUE_BYTES,
    ActionAttempt,
    ActionDeploymentRequest,
    ActionEnvironment,
    ActionEnvironmentGate,
    ActionEnvironmentSnapshot,
    ActionEnvironmentVariable,
    ActionJob,
    ActionRun,
    ActionSecret,
    MergePolicy,
    Repository,
    User,
)
from . import deployments, grants, graph, validator
from . import variables as repo_variables
from .variables import next_revision

ENVIRONMENTS_PER_REPO = 100
NAME_LENGTH = 255
MAX_REVIEWERS = 6
MAX_WAIT_MINUTES = 43200
MAX_PATTERNS = 50
PATTERN_LENGTH = 255
COMMENT_LENGTH = 1000
APPROVAL_DAYS = 30
BRANCH_POLICIES = ("all", "protected", "selected")
# Names must fit one URL segment; GitHub compares them case-insensitively.
ROUTE_NAME = rf"[A-Za-z0-9._-]{{1,{NAME_LENGTH}}}"
_NAME = re.compile(rf"{ROUTE_NAME}\Z")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,18})\Z")
_WAIT = re.compile(r"(0|[1-9][0-9]{0,4})\Z")
_PATTERN = re.compile(r"(branch|tag):(.+)\Z")

UNKNOWN = "environment_unknown"
BRANCH_DENIED = "environment_branch_denied"
FORK_REFUSED = "environment_fork_refused"
REJECTED = "environment_rejected"
EXPIRED = "environment_approval_expired"
INVALIDATED = "environment_approval_invalidated"
PENDING = "environment_pending"
RECEIVER_UNRESOLVED = "environment_receiver_unresolved"


def canonical_name(name):
    if not _NAME.match(name) or not name.strip("."):
        raise invalid(
            f"Environment names hold 1 to {NAME_LENGTH} letters, digits, '.', '_' or '-', "
            "and are not only dots."
        )
    return name


def _version(text):
    if not _VERSION.match(text):
        raise invalid("Expected the environment's current version, or 0 to create it.")
    return int(text)


def _conflict():
    return Problem(
        409,
        "actions_environment_conflict",
        "The environment changed since that version; reload it and retry.",
    )


def _glob(pattern):
    """GitHub matches deployment patterns with File.fnmatch: `*` and `?` stay within one path
    segment and `**` crosses segments. Character classes are refused rather than half-supported."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _patterns(text, policy):
    lines = [line for line in text.split("\n") if line]
    if policy != "selected":
        if lines:
            raise invalid("Patterns apply only to the selected branch policy.")
        return []
    if not 1 <= len(lines) <= MAX_PATTERNS:
        raise invalid(f"The selected branch policy needs 1 to {MAX_PATTERNS} patterns, one per line.")
    for line in lines:
        match = _PATTERN.match(line)
        if (
            match is None
            or len(match.group(2)) > PATTERN_LENGTH
            or any(c in match.group(2) for c in "[\\")
            or any(ord(c) < 32 or ord(c) == 127 for c in line)
        ):
            raise invalid(
                f"Each pattern is 'branch:<pattern>' or 'tag:<pattern>' with at most {PATTERN_LENGTH} "
                "characters; '*', '**' and '?' are wildcards and '[' or '\\' are refused."
            )
    return sorted(set(lines))


def _members(repo):
    return Repository.objects.filter(pk=repo.pk)


def is_member(repo, user_id):
    """True when the user is the owner, holds a grant or belongs to a team of the repository."""
    user = User.objects.filter(pk=user_id, is_active=True).first()
    return user is not None and _members(repo).filter(member_condition(user)).exists()


def _reviewers(repo, text):
    names = [n for n in text.split(",") if n]
    if len(names) > MAX_REVIEWERS or len(set(names)) != len(names):
        raise invalid(f"List at most {MAX_REVIEWERS} distinct reviewers, separated by commas.")
    users = {u.username: u for u in User.objects.filter(username__in=names, is_active=True)}
    ids = []
    for name in names:
        user = users.get(name)
        if user is None or not is_member(repo, user.pk):
            raise invalid(f"Reviewer {name[:64]!r} is not a member of this repository.")
        ids.append(user.pk)
    return sorted(ids)


def serialize(row):
    usernames = dict(User.objects.filter(pk__in=row.reviewers).values_list("pk", "username"))
    return {
        "name": row.name,
        "version": row.version,
        "reviewers": sorted(usernames.get(pk, "") for pk in row.reviewers),
        "wait_timer": row.wait_minutes,
        "branch_policy": row.branch_policy,
        "patterns": list(row.patterns),
        "receiver": row.receiver,
        "updated_at": row.updated_at,
        "updated_by": row.updated_by.username,
    }


def listing(repo):
    rows = ActionEnvironment.objects.filter(repo=repo).select_related("updated_by").order_by("key")
    return {"items": [serialize(row) for row in rows]}


def _find(repo, name):
    return ActionEnvironment.objects.filter(repo=repo, key=canonical_name(name).lower()).first()


def detail(repo, name):
    row = _find(repo, name)
    if row is None:
        raise missing()
    return serialize(row)


def accepts_deployments(target):
    # Extension manifests limit a destination to their declared events. Ordinary destinations
    # have no manifest and can also receive the separately configured deployment protocol.
    return target is not None and (target.manifest is None or "deployment.requested" in target.allowed_events)


def _receiver_fields(name):
    """The receiver fields an environment stores for destination `name`, or empty ones for "".

    Raises a Problem unless the destination file is readable and names `name`."""
    if name == "":
        return {"receiver": None, "receiver_generation": None, "receiver_revision": None}
    state, targets = destinations.configuration()
    if state != "ready":
        raise Problem(
            409,
            "actions_receiver_unavailable",
            "The operator's destination file is missing or invalid, so no receiver can be chosen.",
        )
    target = targets.get(name)
    if not accepts_deployments(target):
        raise invalid("Choose a deployment receiver without an extension event restriction, or leave it empty.")
    return {
        "receiver": target.name,
        "receiver_generation": target.generation,
        "receiver_revision": target.revision,
    }


def write(repo, user, name, version, reviewers, wait_timer, branch_policy, patterns, receiver=None):
    """Create the environment (`version` "0") or replace the rules of its current `version`.

    `receiver` names the operator destination that receives the environment's deployment
    requests, "" removes it, and None (the field omitted, as older clients do) keeps the current
    one. Naming a destination stores its current generation and revision; a request goes out
    only while the destination still has both.

    Run inside the request's write transaction. A change fails every job still waiting on the
    environment, since the rules it was admitted or approved under no longer hold.
    """
    name, expected = canonical_name(name), _version(version)
    if branch_policy not in BRANCH_POLICIES:
        raise invalid("branch_policy is all, protected or selected.")
    if not _WAIT.match(wait_timer) or int(wait_timer) > MAX_WAIT_MINUTES:
        raise invalid(f"wait_timer is 0 to {MAX_WAIT_MINUTES} minutes.")
    rules = {
        "reviewers": _reviewers(repo, reviewers),
        "wait_minutes": int(wait_timer),
        "branch_policy": branch_policy,
        "patterns": _patterns(patterns, branch_policy),
    }
    if receiver is not None:
        rules.update(_receiver_fields(receiver))
    now = timezone.now()
    row = ActionEnvironment.objects.filter(repo=repo, key=name.lower()).first()
    if expected == 0:
        if row is not None:
            raise _conflict()
        if ActionEnvironment.objects.filter(repo=repo).count() >= ENVIRONMENTS_PER_REPO:
            raise Problem(
                409,
                "actions_environment_limit",
                f"A repository holds at most {ENVIRONMENTS_PER_REPO} environments.",
            )
        row = ActionEnvironment.objects.create(
            repo=repo,
            name=name,
            key=name.lower(),
            version=next_revision(repo),
            updated_by=user,
            created_at=now,
            updated_at=now,
            **rules,
        )
        log(repo, user, "Create Actions environment", row.name)
    else:
        if row is None or row.version != expected:
            raise _conflict()
        revision = next_revision(repo)
        updated = ActionEnvironment.objects.filter(pk=row.pk, version=expected).update(
            version=revision, updated_by=user, updated_at=max(now, row.updated_at), **rules
        )
        if updated != 1:
            raise _conflict()
        _end_waiting(row.pk, now)
        row.version = revision
        log(repo, user, "Update Actions environment", row.name)
    return {"name": row.name, "version": row.version}


def delete(repo, user, name, version):
    """Delete the environment at its current `version`; jobs waiting on it fail."""
    expected = _version(version)
    row = _find(repo, name)
    if row is None or row.version != expected:
        raise _conflict()
    ActionEnvironment.objects.filter(pk=row.pk).delete()
    _end_waiting(row.pk, timezone.now())
    log(repo, user, "Delete Actions environment", row.name)
    return {"name": row.name, "deleted": True}



# --------------------------------------------------------------------------- variables


def _environment(repo, name, version):
    """The environment at `version`, or the conflict an outdated client gets."""
    expected = _version(version)
    row = _find(repo, name)
    if row is None:
        raise missing()
    if expected != row.version:
        raise _conflict()
    return row


def variables_listing(repo, name):
    env = _find(repo, name)
    if env is None:
        raise missing()
    rows = ActionEnvironmentVariable.objects.filter(environment=env).select_related("updated_by").order_by("name")
    return {"environment": env.name, "version": env.version, "items": [_variable(row) for row in rows]}


def _variable(row, *, value=False):
    data = {
        "name": row.name,
        "size": len(row.value.encode()),
        "updated_at": row.updated_at,
        "updated_by": row.updated_by.username,
    }
    if value:
        data["value"] = row.value
    return data


def variable_detail(repo, name, variable):
    env = _find(repo, name)
    row = (
        None
        if env is None
        else ActionEnvironmentVariable.objects.filter(environment=env, name=repo_variables.canonical_name(variable))
        .select_related("updated_by")
        .first()
    )
    if row is None:
        raise missing()
    return {"environment": env.name, "version": env.version, **_variable(row, value=True)}


def variable_write(repo, user, name, variable, value, version):
    """Create or replace an environment variable while the environment is at `version`.

    Run inside the request's write transaction. The write advances the environment's version (in
    SQL), so jobs waiting on it fail as invalidated, like after a rule change. Returns the names and
    the environment's new version only, so the stored receipt never holds the value.
    """
    variable = repo_variables.canonical_name(variable)
    if not value or len(value.encode()) > ACTION_VARIABLE_VALUE_BYTES:
        raise invalid(f"Variable values hold 1 to {ACTION_VARIABLE_VALUE_BYTES} bytes.")
    env = _environment(repo, name, version)
    rows = ActionEnvironmentVariable.objects.filter(environment=env)
    row = rows.filter(name=variable).first()
    others = rows.exclude(pk=row.pk) if row else rows
    if row is None and others.count() >= ACTION_ENVIRONMENT_VARIABLES:
        raise Problem(
            409,
            "actions_variable_limit",
            f"An environment holds at most {ACTION_ENVIRONMENT_VARIABLES} variables.",
        )
    used = sum(len(n.encode()) + len(v.encode()) for n, v in others.values_list("name", "value").iterator(chunk_size=16))
    if used + len(variable.encode()) + len(value.encode()) > ACTION_ENVIRONMENT_VARIABLE_BYTES:
        raise Problem(
            409,
            "actions_variable_limit",
            f"An environment's variables hold at most {ACTION_ENVIRONMENT_VARIABLE_BYTES // 1024} KiB "
            "of names and values together.",
        )
    now = timezone.now()
    if row is None:
        ActionEnvironmentVariable.objects.create(
            environment=env, repo=repo, name=variable, value=value, updated_by=user, created_at=now, updated_at=now
        )
        action = "Create Actions environment variable"
    else:
        ActionEnvironmentVariable.objects.filter(pk=row.pk).update(
            value=value, updated_by=user, updated_at=max(now, row.updated_at)
        )
        action = "Update Actions environment variable"
    _end_waiting(env.pk, now)
    env.refresh_from_db(fields=["version"])
    log(repo, user, action, f"{env.name} {variable}"[:200])
    return {"environment": env.name, "name": variable, "version": env.version}


def variable_delete(repo, user, name, variable, version):
    """Delete an environment variable while the environment is at `version`."""
    variable = repo_variables.canonical_name(variable)
    env = _environment(repo, name, version)
    deleted, _ = ActionEnvironmentVariable.objects.filter(environment=env, name=variable).delete()
    if deleted != 1:
        raise missing()
    _end_waiting(env.pk, timezone.now())
    env.refresh_from_db(fields=["version"])
    log(repo, user, "Delete Actions environment variable", f"{env.name} {variable}"[:200])
    return {"environment": env.name, "name": variable, "version": env.version, "deleted": True}


def _snapshot(env, now):
    """Record the environment's variables at its current revision, once."""
    if ActionEnvironmentSnapshot.objects.filter(environment_pk=env.pk, revision=env.version).exists():
        return
    values = dict(
        ActionEnvironmentVariable.objects.filter(environment=env).order_by("name").values_list("name", "value")
    )
    ActionEnvironmentSnapshot.objects.create(
        repo_id=env.repo_id,
        environment_pk=env.pk,
        revision=env.version,
        variables=values,
        receiver=env.receiver,
        receiver_generation=env.receiver_generation,
        receiver_revision=env.receiver_revision,
        created_at=now,
    )


def job_vars(job):
    """The `vars` context a job runs with: the attempt's repository snapshot, overridden by the
    variables of the environment revision its gate opened at."""
    values = graph.attempt_vars(job.attempt_id)
    gate = ActionEnvironmentGate.objects.filter(job=job).values_list("environment_pk", "revision").first()
    if gate is not None:
        snap = (
            ActionEnvironmentSnapshot.objects.filter(environment_pk=gate[0], revision=gate[1])
            .values_list("variables", flat=True)
            .first()
        )
        values.update(snap or {})
    return values

# --------------------------------------------------------------------------- gates


def admits(env, repo, ref):
    """Whether the environment's deployment branch policy admits `ref` (`GITHUB_REF`).

    A dispatched run has no ref yet, so only an environment without branch restrictions admits it.
    Unlike GitHub, the protected policy admits nothing when no branch is protected.
    """
    if env.branch_policy == "all":
        return True
    if ref.startswith("refs/heads/"):
        kind, short = "branch", ref[len("refs/heads/"):]
    elif ref.startswith("refs/tags/"):
        kind, short = "tag", ref[len("refs/tags/"):]
    else:
        return False
    if env.branch_policy == "protected":
        return kind == "branch" and MergePolicy.objects.filter(repo=repo, branch=short, protected=True).exists()
    for line in env.patterns:
        pattern_kind, _, pattern = line.partition(":")
        if pattern_kind == kind and _glob(pattern).match(short):
            return True
    return False


def binding(job, env):
    """Digest of everything an approval covers: the job row, its attempt and run, and the
    environment revision, plus the versions of the repository secrets the job reads. The job
    digest already covers the plan, its `needs` values, inputs, requested permissions, `github`
    context and secret names."""
    attempt = job.attempt
    run = attempt.run
    facts = {
        "repo": job.repo_id,
        "environment": env.pk,
        "revision": env.version,
        "run": run.pk,
        "source_commit": run.source_commit,
        "attempt": attempt.pk,
        "actor": attempt.actor_id,
        "event_actor": attempt.event_actor_id,
        "policy": attempt.policy_id,
        "policy_version": attempt.policy_version,
        "graph_digest": attempt.graph_digest,
        "inputs": attempt.inputs,
        "visibility_version": attempt.visibility_version,
        "mode_version": attempt.mode_version,
        "job": job.pk,
        "call_path": job.call_path,
        "job_id": job.job_id,
        "matrix_key": job.matrix_key,
        "job_digest": job.job_digest,
    }
    names = (job.plan or {}).get("secrets")
    if names:
        # Environment secrets advance the revision above; repository secrets have their own
        # versions, so rotating one after approval invalidates it too. Only jobs that read
        # secrets carry the field, which keeps the digests of other gates unchanged.
        from . import secret_store  # secret_store imports this module

        sources = sorted(set(secret_store.repository_sources(job).values()))
        versions = dict(ActionSecret.objects.filter(repo_id=job.repo_id, name__in=sources).values_list("name", "version"))
        facts["secrets"] = {name: versions.get(name) for name in sources}
    return validator.sha256_bytes(validator.canonical_json(facts).encode("utf-8"))


def _ref(job):
    return str(((job.plan or {}).get("github") or {}).get("ref") or "")


def open_gate(job, name, now):
    """Hold a new waiting job behind environment `name`. Returns a failure reason or None."""
    if not name:
        return None
    # A fork revision never deploys: its run gets no gate, approval, deployment or environment variables.
    if (job.plan or {}).get("event_trust") == grants.UNTRUSTED_FORK:
        return FORK_REFUSED
    env = ActionEnvironment.objects.filter(repo_id=job.repo_id, key=name.lower()).first()
    if env is None:
        return UNKNOWN
    if not admits(env, job.repo, _ref(job)):
        return BRANCH_DENIED
    _snapshot(env, now)
    gate = ActionEnvironmentGate.objects.create(
        job=job,
        repo_id=job.repo_id,
        environment_pk=env.pk,
        environment_name=env.name,
        revision=env.version,
        needs_review=bool(env.reviewers),
        release_at=now + timedelta(minutes=env.wait_minutes),
        expires_at=now + timedelta(days=APPROVAL_DAYS),
        digest=binding(job, env),
        status="pending" if env.reviewers else "approved",
        created_at=now,
    )
    deployments.create(job, gate, now)
    if env.reviewers or env.wait_minutes:
        job.reason = PENDING
        job.save(update_fields=["reason"])
    return None


def holding_gates():
    """Gates (of the outer job, `OuterRef("pk")`) whose environment has a request in a holding
    state. Matching by repository and case-folded name keeps the hold across a deleted and
    recreated environment."""
    blocking = ActionDeploymentRequest.objects.filter(
        repo_id=OuterRef("repo_id"),
        environment_key=Lower(OuterRef("environment_name")),
        state__in=ACTION_DEPLOYMENT_REQUEST_HOLDING,
    )
    return ActionEnvironmentGate.objects.filter(job_id=OuterRef("pk")).filter(Exists(blocking))


def holds(repo_id, environment_name):
    """Whether a request to `environment_name` of the repository is pending, sending or unresolved."""
    return ActionDeploymentRequest.objects.filter(
        repo_id=repo_id,
        environment_key=environment_name.lower(),
        state__in=ACTION_DEPLOYMENT_REQUEST_HOLDING,
    ).exists()


def held(queryset, now):
    """Exclude jobs whose environment gate has not released them yet, and jobs whose environment
    has a deployment request the receiver has not settled."""
    return (
        queryset.exclude(environment_gate__status="pending")
        .exclude(environment_gate__release_at__gt=now)
        .exclude(Exists(holding_gates()))
    )


def released_at(job):
    """When the job's gate released it, or None without a gate. The capacity wait starts here."""
    gate = ActionEnvironmentGate.objects.filter(job=job).first()
    if gate is None:
        return None
    released = max(gate.release_at, gate.decided_at) if gate.decided_at else gate.release_at
    # A receiver can hold an already-approved job longer than the pool capacity timeout.
    last_resolution = (
        ActionDeploymentRequest.objects.filter(
            repo_id=job.repo_id, environment_key=gate.environment_name.lower(), resolved_at__gt=released
        )
        .order_by("-resolved_at")
        .values_list("resolved_at", flat=True)
        .first()
    )
    return last_resolution or released


def approval_refusal(job, gate, env, now):
    """Revalidate the approval at launch and before an external deployment effect."""
    if gate.status != "approved" or gate.release_at > now:
        return INVALIDATED
    if env is None or env.version != gate.revision or binding(job, env) != gate.digest:
        return INVALIDATED
    if not admits(env, job.repo, _ref(job)):
        return BRANCH_DENIED
    if gate.decided_by_id is not None and (
        gate.decided_by_id not in env.reviewers or not is_member(job.repo, gate.decided_by_id)
    ):
        return INVALIDATED
    return None


def recheck(job, now):
    """Reason the job may no longer launch under its gate, or None (also without a gate)."""
    gate = ActionEnvironmentGate.objects.filter(job=job).first()
    if gate is None:
        return None
    env = ActionEnvironment.objects.filter(pk=gate.environment_pk, repo_id=job.repo_id).first()
    if reason := approval_refusal(job, gate, env, now):
        return reason
    # A job claimed before an earlier deployment's request was written must not launch past it.
    if holds(job.repo_id, gate.environment_name):
        return RECEIVER_UNRESOLVED
    return None


def gate_ending(reason):
    """The status a refused job's gate ends with: a receiver hold leaves the approval standing."""
    return "approved" if reason == RECEIVER_UNRESOLVED else "invalidated"


def fail(job, reason, now, *, status="invalidated"):
    """End a waiting or leased-but-unlaunched job as failed by its environment. An undecided or
    approved gate ends with `status`; a rejected one keeps its decision."""
    ActionEnvironmentGate.objects.filter(job=job, status__in=("pending", "approved")).update(status=status)
    graph.finish_waiting(job, "failed", "failure", reason, now)
    graph.fail_fast(job, now)
    graph.refresh_attempt(job.attempt)


def _end_waiting(environment_pk, now):
    """Fail every job still waiting on an environment whose rules changed or that was deleted."""
    attempts = []
    gates = ActionEnvironmentGate.objects.select_related("job", "job__attempt").filter(
        environment_pk=environment_pk, job__status="waiting", status__in=("pending", "approved")
    )
    for gate in gates.order_by("pk"):
        job = ActionJob.objects.select_related("attempt").get(pk=gate.job_id)
        if job.status != "waiting":
            continue
        fail(job, INVALIDATED, now)
        attempts.append(job.attempt_id)
    _advance_after_commit(attempts)


def _advance_after_commit(attempt_ids):
    for attempt_id in dict.fromkeys(attempt_ids):
        transaction.on_commit(lambda a=attempt_id: graph.advance_quietly(a))


def expire(*, repo=None, limit=32, now=None):
    """Reconciler pass: fail jobs whose approval stayed pending past its expiry. Returns the
    attempt IDs to advance."""
    now = now or timezone.now()
    due = ActionEnvironmentGate.objects.filter(status="pending", expires_at__lte=now, job__status="waiting")
    if repo is not None:
        due = due.filter(repo=repo)
    attempts = []
    for gate_pk in list(due.order_by("expires_at", "pk").values_list("pk", flat=True)[:limit]):
        with transaction.atomic():
            gate = ActionEnvironmentGate.objects.filter(pk=gate_pk, status="pending").first()
            if gate is None:
                continue
            job = ActionJob.objects.select_related("attempt").get(pk=gate.job_id)
            if job.status != "waiting":
                continue
            fail(job, EXPIRED, now, status="expired")
            attempts.append(job.attempt_id)
    return attempts


# --------------------------------------------------------------------------- reviews


def _latest_attempt(repo, run_id):
    run = ActionRun.objects.filter(repo=repo, pk=run_id).first()
    if run is None:
        raise missing()
    return ActionAttempt.objects.filter(run=run).order_by("-attempt_number").select_related("run").first()


def _pending(attempt):
    return (
        ActionEnvironmentGate.objects.select_related("job", "decided_by")
        .filter(job__attempt=attempt, job__status="waiting", status="pending")
        .order_by("environment_name", "job_id")
    )


def pending(repo, user, run_id):
    """The run's latest-attempt jobs waiting for review, and whether `user` may decide each.
    Each item's `id` names its gate; a decision must send back the gates it was based on."""
    attempt = _latest_attempt(repo, run_id)
    envs = {e.pk: e for e in ActionEnvironment.objects.filter(repo=repo)}
    starters = {attempt.actor_id, attempt.event_actor_id}
    now = timezone.now()
    items = []
    for gate in _pending(attempt):
        env = envs.get(gate.environment_pk)
        items.append(
            {
                "id": gate.pk,
                "environment": gate.environment_name,
                "job_id": gate.job.job_id,
                "job_name": (gate.job.plan or {}).get("job_name") or gate.job.job_id,
                "matrix_key": gate.job.matrix_key,
                "wait_timer_ends_at": gate.release_at,
                "expires_at": gate.expires_at,
                "current_user_can_approve": bool(
                    env is not None
                    and env.version == gate.revision
                    and user.pk in env.reviewers
                    and user.pk not in starters
                    and now < gate.expires_at
                ),
            }
        )
    return {"run_id": attempt.run_id, "attempt": attempt.attempt_number, "items": items}


def _gate_ids(text):
    ids = []
    for part in text.split(","):
        if not part.isascii() or not part.isdigit() or part.startswith("0") or len(part) > 19:
            raise invalid("gates lists the pending deployment IDs the decision covers, separated by commas.")
        ids.append(int(part))
    if len(set(ids)) != len(ids):
        raise invalid("gates names each pending deployment once.")
    return set(ids)


def decide(repo, user, run_id, environments, gates, state, comment):
    """Approve or reject the run's pending jobs in `environments`.

    Run inside the request's write transaction. `gates` must name exactly the pending gates of
    the run's latest attempt in those environments, as the caller last listed them, so a decision
    prepared for one attempt or one set of jobs never lands on another. The caller must be a
    listed reviewer of each environment and must not have started the run. A gate past its
    expiry expires instead of taking the decision, and a job whose binding changed since its gate
    opened fails as invalidated. A job that ended while the decision ran (for example cancelled
    by an earlier cell's fail-fast) is left as it is.
    """
    if state not in ("approved", "rejected"):
        raise invalid("state is approved or rejected.")
    if len(comment) > COMMENT_LENGTH or "\x00" in comment:
        raise invalid(f"A comment holds at most {COMMENT_LENGTH} characters.")
    names = [n for n in environments.split(",") if n]
    if not 1 <= len(names) <= MAX_PATTERNS:
        raise invalid("Name the environments to decide, separated by commas.")
    expected = _gate_ids(gates)
    keys = {canonical_name(n).lower() for n in names}
    attempt = _latest_attempt(repo, run_id)
    if user.pk in (attempt.actor_id, attempt.event_actor_id):
        raise Problem(403, "actions_self_review", "Reviewers cannot decide a run they started.")
    envs = {e.key: e for e in ActionEnvironment.objects.filter(repo=repo, key__in=keys)}
    for key in sorted(keys):
        env = envs.get(key)
        if env is None:
            raise missing()
        if user.pk not in env.reviewers:
            raise forbidden()
    current = [g for g in _pending(attempt) if g.environment_name.lower() in keys]
    if {g.environment_name.lower() for g in current} != keys:
        raise Problem(
            409,
            "actions_environment_not_pending",
            "No job of the run's latest attempt waits for review in one of those environments.",
        )
    if {g.pk for g in current} != expected:
        raise Problem(
            409,
            "actions_deployments_changed",
            "The pending deployments changed since they were listed. List them again and decide.",
        )
    now = timezone.now()
    decided, attempts = [], []
    for gate in current:
        env = envs[gate.environment_name.lower()]
        job = ActionJob.objects.select_related("attempt", "attempt__run").get(pk=gate.job_id)
        if job.status != "waiting":
            outcome = job.status
        elif now >= gate.expires_at:
            fail(job, EXPIRED, now, status="expired")
            outcome = "expired"
        elif env.pk != gate.environment_pk or env.version != gate.revision or binding(job, env) != gate.digest:
            fail(job, INVALIDATED, now)
            outcome = "invalidated"
        else:
            ActionEnvironmentGate.objects.filter(pk=gate.pk, status="pending").update(
                status=state, decided_by=user, decided_at=now, comment=comment
            )
            if state == "rejected":
                fail(job, REJECTED, now)
            elif gate.release_at <= now:
                job.reason = "queued"
                job.save(update_fields=["reason"])
            outcome = state
            log(
                repo,
                user,
                f"{'Approve' if state == 'approved' else 'Reject'} Actions deployment",
                f"{gate.environment_name} run {attempt.run_id}"[:200],
            )
        attempts.append(job.attempt_id)
        decided.append(
            {
                "id": gate.pk,
                "environment": gate.environment_name,
                "job_id": job.job_id,
                "matrix_key": job.matrix_key,
                "status": outcome,
            }
        )
    _advance_after_commit(attempts)
    return {"run_id": attempt.run_id, "attempt": attempt.attempt_number, "items": decided}
