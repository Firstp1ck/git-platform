"""Exclusive owner of ActionJob scheduling, manual dispatch, cancel, rerun, and read views.

M2 supports typed `workflow_dispatch` for single-job secret-free Linux shell
workflows when `settings.ACTIONS_ENABLED` is true and an eligible enrolled
`ActionPool` exists. Execution stays disabled by default independently of the
native runner.
"""

import math
import re

from django.conf import settings
from django.utils import timezone

from .. import artifact_store, merges
from ..access import authorized, forbidden
from ..errors import Problem, invalid, missing
from ..membership import log
from ..models import (
    ACTION_SECRETS_PER_SCOPE,
    ActionArtifactDependency,
    ActionAttempt,
    ActionCallInstance,
    ActionJob,
    ActionJobOutput,
    ActionLogChunk,
    ActionPool,
    ActionRun,
    Repository,
    RunArtifact,
)
from ..models import ActionAttemptGraph as graph_model
from . import admission, bundles, definitions, expressions, grants, graph, manifest, variables

SUPPORTED_INPUT_TYPES = ("string", "boolean", "number", "choice")
SUPPORTED_M2_SHELLS = ("sh", "bash")
MAX_INPUT_BYTES = 4096
MAX_WAITING_RUNS_DEFAULT = 32
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")


def ensure_execution_enabled():
    if not getattr(settings, "ACTIONS_ENABLED", False):
        raise Problem(
            409,
            "actions_execution_disabled",
            "Actions execution is disabled on this installation.",
        )


def _pool_class(event_trust):
    """Untrusted fork runs use isolated pools only, and nothing else runs there."""
    return "isolated" if event_trust == grants.UNTRUSTED_FORK else "standard"


def _pool_matches(pool, repo_id, runner_label, event_trust="trusted"):
    if not pool.enabled or pool.trust_class != _pool_class(event_trust):
        return False
    labels = pool.labels or []
    if runner_label not in labels:
        return False
    eligible = pool.eligible_repos or []
    return "*" in eligible or repo_id in eligible or str(repo_id) in eligible


def find_eligible_pool(repo_id, runner_label, event_trust="trusted"):
    for pool in ActionPool.objects.filter(enabled=True).order_by("id"):
        if _pool_matches(pool, repo_id, runner_label, event_trust):
            return pool
    return None


def validate_dispatch_inputs(declared, supplied):
    """Validate and normalize typed workflow_dispatch inputs without shell evaluation."""
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, dict):
        raise invalid("Expected an object of dispatch inputs.")
    declared = declared or {}

    unknown = sorted(k for k in supplied if k not in declared)
    if unknown:
        raise Problem(
            400,
            "actions_input_unknown",
            f"Unknown workflow_dispatch input: {unknown[0]}.",
        )

    normalized = {}
    for name in sorted(declared):
        spec = declared[name] or {}
        itype = spec.get("type") or "string"
        if itype not in SUPPORTED_INPUT_TYPES:
            raise Problem(
                400,
                "actions_input_unsupported_type",
                f"Unsupported dispatch input type {itype!r} for {name}.",
            )
        required = bool(spec.get("required"))
        default = spec.get("default")
        has_supplied = name in supplied and supplied[name] is not None
        raw_val = supplied[name] if has_supplied else default

        if raw_val is None:
            if required:
                raise Problem(
                    400,
                    "actions_input_required",
                    f"Required workflow_dispatch input {name!r} is missing.",
                )
            normalized[name] = ""
            continue

        if itype == "string":
            if not isinstance(raw_val, str) or "\0" in raw_val:
                raise Problem(
                    400,
                    "actions_input_type",
                    f"Input {name!r} requires a UTF-8 string without NUL bytes.",
                )
            if len(raw_val.encode("utf-8")) > MAX_INPUT_BYTES:
                raise Problem(
                    400,
                    "actions_input_limit",
                    f"Input {name!r} exceeds {MAX_INPUT_BYTES} bytes.",
                )
            normalized[name] = raw_val
        elif itype == "boolean":
            if isinstance(raw_val, bool):
                normalized[name] = raw_val
            elif isinstance(raw_val, str) and raw_val.lower() in ("true", "false"):
                normalized[name] = raw_val.lower() == "true"
            else:
                raise Problem(
                    400,
                    "actions_input_type",
                    f"Input {name!r} requires a boolean value.",
                )
        elif itype == "number":
            if isinstance(raw_val, bool):
                raise Problem(
                    400,
                    "actions_input_type",
                    f"Input {name!r} requires a finite number.",
                )
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                raise Problem(
                    400,
                    "actions_input_type",
                    f"Input {name!r} requires a finite number.",
                ) from None
            if not math.isfinite(num):
                raise Problem(
                    400,
                    "actions_input_type",
                    f"Input {name!r} requires a finite number.",
                )
            normalized[name] = int(num) if num.is_integer() else num
        elif itype == "choice":
            options = spec.get("options") or []
            if not isinstance(raw_val, str) or raw_val not in options:
                raise Problem(
                    400,
                    "actions_input_choice",
                    f"Input {name!r} must be one of the declared options.",
                )
            normalized[name] = raw_val

    return normalized


def build_job_plan(
    validated, jp, normalized_inputs, pool, *, repo=None, policy=None, call=None, event_trust="trusted"
):
    """Build one job's immutable Linux plan (shell steps and pinned local/remote actions).

    Matrix values, `needs` and strategy are added per cell when the job graph materializes it.
    `call` is set for a job inside a reusable workflow: {"workflow_permissions", "caller_ceiling",
    "secret_scope"} from its callee file and the calling jobs, so its permissions can only narrow
    and it reads only the secrets passed down to it.
    Returns (runner_label, plan).
    """
    if jp.get("uses"):
        raise Problem(
            400,
            "actions_m2_unsupported",
            "Reusable workflow calls are not enabled for execution yet.",
        )
    runner_label = jp.get("runs_on")
    if not isinstance(runner_label, str) or not runner_label:
        raise Problem(
            400,
            "actions_m2_unsupported",
            "Execution requires a single literal Linux runner label.",
        )
    steps_raw = jp.get("steps") or []
    if not steps_raw:
        raise Problem(
            400,
            "actions_m2_unsupported",
            "Workflow job must declare at least one step.",
        )

    # Index approved local action content digests by relative directory
    local_action_digests = {}
    for dep in validated.get("local_dependencies") or []:
        if dep.get("kind") == "local_action":
            action_file = dep.get("file") or ""
            action_dir = action_file.rsplit("/", 1)[0] if "/" in action_file else ""
            if action_dir and dep.get("content_tree_sha256"):
                local_action_digests[action_dir] = dep["content_tree_sha256"]

    # Index approved remote pins from the validated workflow/policy
    approved_pins = {
        p["ref"]: p for p in (validated.get("pins") or []) if p.get("ref") and p.get("commit")
    }

    steps = []
    for item in steps_raw:
        wd = item.get("working_directory")
        if wd is not None:
            if (
                not isinstance(wd, str)
                or wd.startswith("/")
                or "\\" in wd
                or "\0" in wd
                or ".." in wd.split("/")
            ):
                raise Problem(
                    400,
                    "actions_invalid_working_directory",
                    "Step working-directory must stay inside the job workspace.",
                )
        timeout_min = item.get("timeout_minutes")
        step_timeout = (
            min(int(timeout_min) * 60, pool.job_timeout_seconds)
            if timeout_min is not None and int(timeout_min) > 0
            else pool.job_timeout_seconds
        )
        if item.get("uses"):
            parsed_ref = bundles.parse_action_ref(item["uses"])
            if parsed_ref["kind"] == "docker":
                raise Problem(
                    400,
                    "actions_docker_unsupported_m4",
                    "Docker container actions start in M5.",
                )
            step_spec = {
                "ordinal": int(item["ordinal"]),
                "phase": "main",
                "id": item.get("id") or "",
                "name": item.get("name") or f"Run {item['uses']}",
                "uses": item["uses"],
                "action_kind": parsed_ref["kind"],
                "with_inputs": dict(item.get("with_inputs") or {}),
                "run": None,
                "shell": "",
                "working_directory": wd or "",
                "env": dict(item.get("env") or {}),
                "if_expr": item.get("if_expr"),
                "continue_on_error": step_continue_on_error(item.get("continue_on_error")),
                "timeout_seconds": step_timeout,
            }
            if parsed_ref["kind"] == "local":
                rel_dir = parsed_ref["path"]
                expected_sha = local_action_digests.get(rel_dir)
                if not expected_sha:
                    raise Problem(
                        409,
                        "actions_local_unapproved",
                        f"Local action ./{rel_dir} has no approved content digest.",
                    )
                step_spec["local_path"] = rel_dir
                step_spec["expected_content_sha256"] = expected_sha
            else:
                approved = approved_pins.get(item["uses"]) or {}
                resolved = bundles.resolve_remote_action(
                    item["uses"], expected_commit=approved.get("commit")
                )
                if not approved.get("content_sha256"):
                    raise Problem(
                        409,
                        "actions_bundle_unapproved",
                        f"Remote action {item['uses']!r} has no approved bundle digest.",
                    )
                if resolved["content_sha256"] != approved["content_sha256"]:
                    raise Problem(
                        409,
                        "actions_digest_mismatch",
                        f"Action {item['uses']!r} content digest changed since approval.",
                    )
                step_spec["resolved_action"] = resolved
            steps.append(step_spec)
            continue

        if not isinstance(item.get("run"), str) or not item["run"].strip():
            raise Problem(
                400,
                "actions_m2_unsupported",
                "Every run step must declare a non-empty run script.",
            )
        shell = item.get("shell") or "bash"
        if shell not in SUPPORTED_M2_SHELLS:
            raise Problem(
                400,
                "actions_m2_unsupported",
                f"Supports only bash and sh shells (got {shell!r}).",
            )
        steps.append(
            {
                "ordinal": int(item["ordinal"]),
                "phase": "main",
                "id": item.get("id") or "",
                "name": item.get("name") or f"Step {item['ordinal']}",
                "uses": None,
                "run": item["run"],
                "shell": shell,
                "working_directory": wd or "",
                "env": dict(item.get("env") or {}),
                "if_expr": item.get("if_expr"),
                "continue_on_error": step_continue_on_error(item.get("continue_on_error")),
                "timeout_seconds": step_timeout,
            }
        )

    effective_permissions = grants.compute_effective_permissions(
        workflow_spec=(call["workflow_permissions"] if call else validated.get("workflow_permissions")),
        job_spec=jp.get("permissions"),
        repo_policy_ceiling=(policy.max_permissions if policy is not None else None),
        caller_ceiling=(call["caller_ceiling"] if call else None),
        event_trust=event_trust,
    )

    job_timeout_min = jp.get("timeout_minutes")
    job_timeout_seconds = (
        min(int(job_timeout_min) * 60, pool.job_timeout_seconds)
        if job_timeout_min is not None and int(job_timeout_min) > 0
        else pool.job_timeout_seconds
    )

    repo_slug = f"{repo.owner.username}/{repo.name}" if repo is not None else ""
    plan = {
        "version": 1,
        "workflow_path": validated["path"],
        "workflow_name": validated.get("workflow_name") or validated["path"],
        "repository": repo_slug,
        "source_commit": validated["source_commit"],
        "job_id": jp["id"],
        "job_name": jp.get("name") or jp["id"],
        "runner_label": runner_label,
        "permissions": effective_permissions,
        "inputs": normalized_inputs,
        "env": dict(jp.get("env") or {}),
        "steps": steps,
        "expected_steps": [s["ordinal"] for s in steps],
        "limits": {
            "vcpus": pool.vcpus,
            "memory_mib": pool.memory_mib,
            "swap_mib": pool.swap_mib,
            "pids_max": pool.pids_max,
            "scratch_mib": pool.scratch_mib,
            "log_bytes_max": pool.log_bytes_max,
            "job_timeout_seconds": job_timeout_seconds,
            "run_timeout_seconds": pool.run_timeout_seconds,
            "setup_timeout_seconds": pool.setup_timeout_seconds,
            "cleanup_timeout_seconds": pool.cleanup_timeout_seconds,
            "egress_policy": pool.egress_policy,
        },
    }
    if call is not None and isinstance(call.get("workflow_file"), str):
        # The called workflow's own file, for the `job_workflow_ref` identity claim.
        plan["workflow_file"] = call["workflow_file"]
    names = _secret_names(jp, steps)
    if names:
        plan["secrets"] = names
        if call is not None:
            plan["secret_sources"] = _called_secret_sources(names, call)
    if jp.get("environment"):
        plan["environment"] = jp["environment"]
        # Both are part of the job digest, so an approval covers the URL template and whether
        # the job records a deployment.
        plan["deployment"] = jp.get("deployment") is not False
        if isinstance(jp.get("environment_url"), str):
            plan["environment_url"] = jp["environment_url"]
    return runner_label, plan


# An environment and the repository each hold at most 100 secrets.
MAX_JOB_SECRETS = 2 * ACTION_SECRETS_PER_SCOPE


def _called_secret_sources(names, call):
    """{name: repository secret} for the names a called job reads that its callers passed.

    On GitHub a called workflow reads only what its caller passes, so a name outside the scope
    is delivered empty. `secret_scope` None means every caller up to the top level inherited.
    """
    scope = call.get("secret_scope", {})
    if scope is None:
        return {name: name for name in names}
    return {name: scope[name] for name in names if name in scope}


def _secret_names(jp, steps):
    """Sorted secret names the job's templates read; `GITHUB_TOKEN` is the job token, not stored.

    Only template fields are scanned, never event data, which can hold `${{` text of its own.
    """
    port = expressions.module()
    texts = [*(jp.get("env") or {}).values(), *(jp.get("outputs") or {}).values()]
    conditions = [jp.get("if_expr")]
    for step in steps:
        # Step names are shown as written, never evaluated, so a secret there is not delivered.
        texts += [step.get("run"), step.get("working_directory"), step.get("continue_on_error")]
        texts += [*(step.get("env") or {}).values(), *(step.get("with_inputs") or {}).values()]
        conditions.append(step.get("if_expr"))
    names = set()
    try:
        for text in texts:
            names |= port.secret_names(text)
        read_in_condition = any(port.condition_secret_names(c) for c in conditions if c is not None)
    except port.SecretAccessError:
        raise Problem(
            400,
            "actions_secrets_dynamic",
            f"Job {jp['id']!r} reads the secrets context other than as secrets.NAME.",
        ) from None
    if read_in_condition:
        raise Problem(400, "actions_secrets_condition", f"Job {jp['id']!r} reads secrets in an if: condition.")
    names.discard("GITHUB_TOKEN")
    if len(names) > MAX_JOB_SECRETS:
        raise Problem(400, "actions_secrets_too_many", f"Job {jp['id']!r} reads more than {MAX_JOB_SECRETS} secrets.")
    return sorted(names)


class _TemplateBuilder:
    """Resolves pools and plans for graph.build_templates."""

    def __init__(self, validated, normalized_inputs, repo, policy, event=None):
        self.validated = validated
        self.normalized_inputs = normalized_inputs
        self.repo = repo
        self.policy = policy
        self.event = event
        self.trust = (event or {}).get("event_trust") or "trusted"

    def job(self, jp, call=None):
        """Return (pool, runner_label, plan) for one job; raise Problem when it cannot run here."""
        label = jp.get("runs_on")
        if not isinstance(label, str) or not label:
            raise Problem(
                400,
                "actions_m2_unsupported",
                "Execution requires a single literal Linux runner label.",
            )
        pool = find_eligible_pool(self.repo.pk, label, self.trust)
        if pool is None:
            kind = "isolated " if self.trust == grants.UNTRUSTED_FORK else ""
            raise Problem(
                409,
                "actions_pool_unavailable",
                f"No enabled eligible {kind}Linux runner pool is enrolled for label {label!r}.",
            )
        runner_label, plan = build_job_plan(
            self.validated,
            jp,
            self.normalized_inputs,
            pool,
            repo=self.repo,
            policy=self.policy,
            call=call,
            event_trust=self.trust,
        )
        if self.event:
            plan.update(self.event)
        return pool, runner_label, plan

    def call_ceiling(self, workflow_permissions, jp, caller_ceiling):
        """Effective permissions of a calling job: the ceiling for every job it calls."""
        return grants.compute_effective_permissions(
            workflow_spec=workflow_permissions,
            job_spec=jp.get("permissions"),
            repo_policy_ceiling=(self.policy.max_permissions if self.policy is not None else None),
            caller_ceiling=caller_ceiling,
        )


def _template_builder(validated, normalized_inputs, repo, policy, event=None):
    return _TemplateBuilder(validated, normalized_inputs, repo, policy, event)


def step_continue_on_error(value):
    """A step's `continue-on-error` as planned: a boolean, or an expression string the supervisor
    evaluates when the step fails."""
    if isinstance(value, str) and "${{" in value:
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def queue_limit(templates):
    pools = ActionPool.objects.filter(pk__in={t["pool_id"] for t in templates.values()})
    return min([MAX_WAITING_RUNS_DEFAULT, *(p.max_waiting_runs for p in pools)])


def start_graph(attempt, templates, *, calls=None, workflow_concurrency=None):
    """Store the attempt's graph. Its jobs are created by `advance_after_commit` (or the
    reconciler) once the caller's transaction commits, so the evaluator never runs under it."""
    run = attempt.run
    first_plan = next(iter(templates.values()))["plan"]
    contexts = {
        "github": graph.github_context(run=run, attempt=attempt, plan=first_plan, repo=attempt.repo),
        "inputs": dict(attempt.inputs or {}) if run.event_name == "workflow_dispatch" else {},
        # Repository variables are configuration for trusted code; a fork revision runs without them.
        "vars": {} if first_plan.get("event_trust") == grants.UNTRUSTED_FORK else variables.snapshot(attempt.repo),
    }
    if workflow_concurrency:
        contexts[graph.WORKFLOW_CONCURRENCY_KEY] = workflow_concurrency
    if calls:
        contexts[graph.CALLS_KEY] = calls
    graph.create_graph(attempt, templates, contexts)


def advance_after_commit(result):
    """Create the ready jobs of the run a dispatch, rerun or cancel returned.

    Call outside any transaction, after the write committed. A failed evaluator leaves the work to
    the reconciler, so the caller's committed result never depends on it.
    """
    latest = (result or {}).get("latest_attempt") or {}
    if isinstance(latest.get("id"), int):
        graph.advance_quietly(latest["id"])


def dispatch(repo, actor, policy_id, validated, raw_inputs, request_id, *, trigger_kind="manual"):
    """Create a durable manual workflow_dispatch run, waiting attempt, and waiting job inside SQL."""
    ensure_execution_enabled()
    if trigger_kind not in ("manual", "automatic"):
        raise invalid("Unsupported Actions trigger kind.")
    repo = Repository.objects.select_related("owner", "mode_record").get(pk=repo.pk)
    if not repo.owner.is_active:
        raise forbidden()
    if trigger_kind == "manual":
        authorized(actor, pk=repo.pk, capability="can_push")
        cred = merges.credential(actor)
        actor_user = actor.user
    else:
        if actor.user is None or actor.user.pk != repo.owner_id:
            raise forbidden()
        cred = {}
        actor_user = repo.owner

    policy = definitions.lookup(repo, policy_id)
    latest_policy = definitions.latest_for_path(repo, policy.path)
    if latest_policy is None or latest_policy.pk != policy.pk:
        raise definitions.policy_changed()
    if not policy.enabled:
        raise definitions.policy_disabled()
    if validated["status"] != "valid":
        raise definitions.validation_failed(validated["status"], validated["diagnostics"])
    if validated["path"] != policy.path:
        raise invalid("Validated workflow path does not match policy.")
    if validated["approval_fingerprint"] != policy.approval_fingerprint:
        raise Problem(
            409,
            "actions_approval_mismatch",
            "Workflow or local dependency content does not match the approved policy revision.",
        )
    if "workflow_dispatch" not in (policy.triggers or []):
        raise Problem(
            409,
            "actions_trigger_not_approved",
            "Approved policy does not permit workflow_dispatch.",
        )

    normalized_inputs = validate_dispatch_inputs(
        validated.get("dispatch_inputs") or {}, raw_inputs
    )

    templates, calls = graph.build_templates(
        validated, _template_builder(validated, normalized_inputs, repo, policy)
    )

    waiting_count = ActionAttempt.objects.filter(
        repo=repo, status__in=("waiting", "leased", "running", "cleaning", "cancelling")
    ).count()
    if waiting_count >= queue_limit(templates):
        raise Problem(
            409,
            "actions_queue_full",
            "Repository has reached its waiting Actions run limit.",
        )

    defn = definitions.record_definition(repo, validated)

    run = ActionRun.objects.create(
        repo=repo,
        number=admission._next_run_number(repo),
        event_key=f"dispatch:{request_id}",
        event_name="workflow_dispatch",
        path=policy.path,
        source_commit=validated["source_commit"],
        definition=defn,
        policy=policy,
    )
    attempt = ActionAttempt.objects.create(
        run=run,
        repo=repo,
        attempt_number=1,
        admission_id=admission._next_admission_id(repo),
        actor=actor_user,
        original_owner=repo.owner,
        trigger_kind=trigger_kind,
        policy=policy,
        policy_version=policy.version,
        visibility_version=repo.visibility_version,
        mode_version=repo.mode_record.version,
        engine_revision=validated.get("engine_revision") or manifest.ENGINE_REVISION,
        inputs=normalized_inputs,
        graph_digest=validated["graph_sha256"],
        status="waiting",
        reason="queued",
        diagnostics=[],
        **cred,
    )
    start_graph(attempt, templates, calls=calls, workflow_concurrency=validated.get("workflow_concurrency"))
    log(repo, actor_user, "Dispatch Actions workflow", f"{policy.path} run #{run.number}")
    return serialize_run(run)


def cancel_run(repo, actor, run_id):
    """Cancel a waiting or active ActionRun inside an IMMEDIATE transaction."""
    authorized(actor, pk=repo.pk, capability="can_push")
    run = ActionRun.objects.filter(repo=repo, pk=run_id).first()
    if run is None:
        raise missing()
    attempt = run.attempts.order_by("-attempt_number").first()
    if attempt is None:
        raise missing()
    if attempt.status in ("succeeded", "failed", "cancelled", "rejected", "invalidated"):
        raise Problem(409, "actions_run_finished", "Run attempt has already finished.")

    now = timezone.now()
    if attempt.status == "pending":
        attempt.status = "invalidated"
        attempt.reason = "cancelled_before_permit"
        attempt.save(update_fields=["status", "reason"])
        log(repo, actor.user, "Cancel Actions run", f"run #{run.number} before launch")
        return serialize_run(run)

    launched = attempt.status not in ("waiting",)
    # Jobs gated on always() or cancelled() may still be created for the cancelled run: the caller
    # runs advance_after_commit once this write commits.
    graph.request_run_cancel(attempt, now)
    graph.refresh_attempt(attempt)
    log(
        repo,
        actor.user,
        "Request Actions cancel" if launched else "Cancel Actions run",
        f"run #{run.number}",
    )
    return serialize_run(run)


def _require_kept_inputs(repo, prev_jobs, rerun_keys, kept_rows):
    """Refuse a partial rerun with `actions_rerun_requires_full` when a job that runs again read
    an artifact, in its previous execution, from a producer the rerun keeps, and that artifact is
    no longer available to the new attempt: expired, purged, its file gone, or made for an
    earlier audience. A producer that runs again makes a fresh artifact, so its reads do not count.

    Reused rows stand for the rows that ran (`reused_from`), on both sides. Only metadata and one
    `lstat` per recorded artifact are read; the bytes are checked again when they are downloaded.
    """
    consumers = {r.reused_from_id or r.pk for r in prev_jobs if r.job_id in rerun_keys}
    producers = {r.reused_from_id or r.pk for r in kept_rows}
    if not consumers or not producers:
        return
    # Matrix cells often download the same archive. Check it once and keep large job plans
    # and attempt contexts out of the admission transaction.
    downloaded = ActionArtifactDependency.objects.filter(consumer_id__in=consumers).values("artifact_id")
    artifacts = (
        RunArtifact.objects.filter(pk__in=downloaded, reservation__job_id__in=producers)
        .select_related("reservation__job__attempt")
        .only(
            "purged", "expires_at", "size", "run_id", "reservation__token", "reservation__repo_id",
            "reservation__job__attempt__visibility_version", "reservation__job__attempt__mode_version",
        )
    )
    now = timezone.now()
    for row in artifacts:
        made_for = row.reservation.job.attempt
        if (
            row.purged
            or row.expires_at <= now
            or made_for.visibility_version != repo.visibility_version
            or made_for.mode_version != repo.mode_record.version
            or not artifact_store.available(row)
        ):
            raise Problem(
                409,
                "actions_rerun_requires_full",
                "An artifact required from a reused job is unavailable. Rerun the whole run.",
            )


def rerun(repo, actor, run_id, *, jobs=None, failed=False):
    """Append a rerun attempt on a terminal ActionRun: full, of selected `jobs`, or of `failed` ones.

    A partial rerun runs the selection and everything that depends on it with fresh jobs and
    workspaces; every other job's finished rows, outputs and call decisions are copied from the
    previous attempt (`reused_from`). The run's original actor stays `github.actor` and must keep
    push access, as must the writer asking for the rerun, whose credential the attempt binds.
    """
    ensure_execution_enabled()
    authorized(actor, pk=repo.pk, capability="can_push")
    repo = Repository.objects.select_related("owner", "mode_record").get(pk=repo.pk)
    if not repo.owner.is_active:
        raise forbidden()

    run = ActionRun.objects.select_related("definition", "policy").filter(repo=repo, pk=run_id).first()
    if run is None:
        raise missing()
    prev_attempt = run.attempts.order_by("-attempt_number").first()
    if prev_attempt is None:
        raise missing()
    if prev_attempt.status not in ("succeeded", "failed", "cancelled", "invalidated", "rejected"):
        raise Problem(409, "actions_run_active", "Wait for the current attempt to finish before rerunning.")

    prev_graph = graph_model.objects.filter(attempt=prev_attempt).first()
    prev_jobs = list(prev_attempt.jobs.order_by("id"))
    if run.definition is None or (prev_graph is None and not prev_jobs):
        raise Problem(409, "actions_rerun_unavailable", "Original run has no executable job plan.")
    calls = None
    if prev_graph is not None:
        templates = prev_graph.templates
        calls = (prev_graph.contexts or {}).get(graph.CALLS_KEY)
    else:
        # Attempts admitted before the job graph existed hold exactly one job row.
        prev_job = prev_jobs[0]
        templates = {
            prev_job.job_id: {
                "name": (prev_job.plan or {}).get("job_name") or prev_job.job_id,
                "needs": [],
                "if_expr": None,
                "strategy": None,
                "continue_on_error": None,
                "outputs": {},
                "pool_id": prev_job.pool_id,
                "pool_policy_revision": prev_job.pool_policy_revision,
                "runner_label": prev_job.runner_label,
                "plan": prev_job.plan,
            }
        }

    latest_policy = definitions.latest_for_path(repo, run.path)
    if latest_policy is None or not latest_policy.enabled:
        raise definitions.policy_disabled()
    if latest_policy.approval_fingerprint != run.definition.approval_fingerprint:
        raise Problem(
            409,
            "actions_approval_mismatch",
            "Active policy no longer matches the pinned workflow revision for this run.",
        )
    if run.event_name not in (latest_policy.triggers or []):
        raise Problem(
            409,
            "actions_trigger_not_approved",
            "Active policy no longer permits this run's trigger.",
        )

    partial = jobs is not None or failed
    kept_rows, kept_instances = [], []
    if partial:
        if prev_graph is None:
            raise Problem(409, "actions_rerun_requires_full", "Only a full rerun is possible for this run.")
        prev_instances = {c.call_path: c for c in prev_attempt.call_instances.all()}
        rerun_keys = graph.rerun_selection(prev_graph, prev_jobs, prev_instances, jobs=jobs, failed=failed)
        for job_id in templates:
            if job_id in rerun_keys:
                continue
            rows = [r for r in prev_jobs if r.job_id == job_id]
            if not rows or any(r.status not in graph.TERMINAL_JOB for r in rows):
                raise Problem(
                    409,
                    "actions_rerun_requires_full",
                    f"Job {job_id!r} did not finish in the previous attempt; rerun the whole run.",
                )
            kept_rows.extend(rows)
        kept_instances = [c for path, c in prev_instances.items() if path not in rerun_keys]

    event_actor = prev_attempt.event_actor or prev_attempt.actor
    if event_actor.pk != actor.user.pk and not admission.event_actor_can_push(event_actor, repo):
        raise Problem(
            409,
            "actions_rerun_actor_unauthorized",
            "The run's original actor is inactive or no longer has push access.",
        )

    for tpl in templates.values():
        pool = ActionPool.objects.filter(pk=tpl["pool_id"]).first()
        trust = (tpl.get("plan") or {}).get("event_trust") or "trusted"
        if pool is None or not _pool_matches(pool, repo.pk, tpl["runner_label"], trust):
            raise Problem(
                409,
                "actions_pool_unavailable",
                "An original execution pool is no longer enabled or eligible.",
            )
        if pool.policy_revision != tpl["pool_policy_revision"]:
            raise Problem(
                409,
                "actions_pool_policy_changed",
                "Pool resource policy changed since the original run; dispatch a new run instead.",
            )
    from . import sources as actions_sources

    if not actions_sources.has_pinned_source(repo, run.source_commit):
        raise Problem(
            409,
            "actions_source_pin_missing",
            "Pinned source commit is no longer available for rerun.",
        )
    waiting_count = ActionAttempt.objects.filter(
        repo=repo, status__in=("waiting", "leased", "running", "cleaning", "cancelling")
    ).count()
    if waiting_count >= queue_limit(templates):
        raise Problem(409, "actions_queue_full", "Repository has reached its waiting Actions run limit.")
    if partial:
        _require_kept_inputs(repo, prev_jobs, rerun_keys, kept_rows)

    cred = merges.credential(actor)
    attempt = ActionAttempt.objects.create(
        run=run,
        repo=repo,
        attempt_number=prev_attempt.attempt_number + 1,
        admission_id=admission._next_admission_id(repo),
        actor=actor.user,
        event_actor=event_actor,
        original_owner=repo.owner,
        trigger_kind="manual",
        policy=latest_policy,
        policy_version=latest_policy.version,
        visibility_version=repo.visibility_version,
        mode_version=repo.mode_record.version,
        engine_revision=prev_attempt.engine_revision,
        inputs=prev_attempt.inputs,
        graph_digest=prev_attempt.graph_digest,
        status="waiting",
        reason="rerun_queued",
        diagnostics=[],
        **cred,
    )
    start_graph(
        attempt,
        templates,
        calls=calls,
        workflow_concurrency=(prev_graph.contexts or {}).get(graph.WORKFLOW_CONCURRENCY_KEY)
        if prev_graph is not None
        else None,
    )
    for row in kept_rows:
        copy = ActionJob.objects.create(
            attempt=attempt,
            repo=repo,
            pool_id=row.pool_id,
            pool_policy_revision=row.pool_policy_revision,
            call_path=row.call_path,
            job_id=row.job_id,
            matrix_key=row.matrix_key,
            runner_label=row.runner_label,
            job_digest=row.job_digest,
            plan=row.plan,
            status=row.status,
            conclusion=row.conclusion,
            reason=row.reason,
            cancel_requested=row.cancel_requested,
            started_at=row.started_at,
            finished_at=row.finished_at,
            published_at=row.published_at,
            log_expires_at=row.log_expires_at,
            # Point at the row that ran, so steps and logs are one hop away after many reruns.
            reused_from_id=row.reused_from_id or row.pk,
        )
        output = ActionJobOutput.objects.filter(job=row).first()
        if output is not None:
            ActionJobOutput.objects.create(job=copy, outputs=output.outputs, dropped=output.dropped)
    for instance in kept_instances:
        ActionCallInstance.objects.create(
            attempt=attempt,
            call_path=instance.call_path,
            run=instance.run,
            inputs=instance.inputs,
            reason=instance.reason,
        )
    log(
        repo,
        actor.user,
        "Rerun Actions workflow",
        f"run #{run.number} attempt {attempt.attempt_number}",
    )
    return serialize_run(run)


def serialize_step(step):
    return {
        "ordinal": step.ordinal,
        "phase": step.phase,
        "step_id": step.step_id,
        "name": step.name,
        "status": step.status,
        "outcome": step.outcome,
        "conclusion": step.conclusion,
        "exit_code": step.exit_code,
        "signal_num": step.signal_num,
        "outputs": step.outputs,
        "started_at": step.started_at,
        "finished_at": step.finished_at,
    }


def serialize_job(job):
    latest_claim = (job.reused_from or job).claims.order_by("-generation").first()
    steps = (
        [serialize_step(s) for s in latest_claim.steps.order_by("phase", "ordinal")]
        if latest_claim is not None
        else []
    )
    now = timezone.now()
    logs_expired = bool(job.log_expires_at is not None and now >= job.log_expires_at)
    return {
        "id": job.pk,
        "call_path": job.call_path,
        "job_id": job.job_id,
        "name": (job.plan or {}).get("job_name") or job.job_id,
        "matrix_key": job.matrix_key,
        "reused_from": job.reused_from_id,
        "runner_label": job.runner_label,
        "job_digest": job.job_digest,
        "status": job.status,
        "conclusion": job.conclusion,
        "reason": job.reason,
        "cancel_requested": job.cancel_requested,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "published_at": job.published_at,
        "log_expires_at": job.log_expires_at,
        "logs_available": bool(job.published_at is not None and not logs_expired),
        "logs_expired": logs_expired,
        "claim_generation": latest_claim.generation if latest_claim is not None else 0,
        "cleanup_verified": latest_claim.cleanup_verified if latest_claim is not None else False,
        "steps": steps,
    }


def serialize_attempt(attempt):
    return {
        "id": attempt.pk,
        "attempt_number": attempt.attempt_number,
        "admission_id": attempt.admission_id,
        "actor": (attempt.event_actor or attempt.actor).username,
        "triggering_actor": attempt.actor.username,
        "trigger_kind": attempt.trigger_kind,
        "policy_id": attempt.policy_id,
        "policy_version": attempt.policy_version,
        "engine_revision": attempt.engine_revision,
        "inputs": attempt.inputs,
        "status": attempt.status,
        "reason": attempt.reason,
        "diagnostics": attempt.diagnostics,
        "created_at": attempt.created_at,
        "jobs": [serialize_job(j) for j in attempt.jobs.order_by("id")],
    }


def serialize_run(run):
    attempts = list(run.attempts.select_related("actor").order_by("-attempt_number"))
    latest = attempts[0] if attempts else None
    return {
        "id": run.pk,
        "number": run.number,
        "path": run.path,
        "event_name": run.event_name,
        "source_commit": run.source_commit,
        "created_at": run.created_at,
        "status": latest.status if latest is not None else "rejected",
        "reason": latest.reason if latest is not None else "",
        "attempt_count": len(attempts),
        "latest_attempt": serialize_attempt(latest) if latest is not None else None,
        "attempts": [
            {
                "id": a.pk,
                "attempt_number": a.attempt_number,
                "admission_id": a.admission_id,
                "status": a.status,
                "reason": a.reason,
                "created_at": a.created_at,
            }
            for a in attempts
        ],
    }


def list_runs(repo):
    return ActionRun.objects.filter(repo=repo).order_by("-number")


def lookup_run(repo, run_id):
    row = ActionRun.objects.filter(repo=repo, pk=run_id).first()
    if row is None:
        raise missing()
    return row


def read_run_logs(repo, run_id, *, attempt_number=None, job_pk=None):
    """Return published, non-expired sanitized logs for one job of a run attempt.

    `job_pk` selects a job of the attempt; without it the attempt's first job is read, which is
    the only job of a single-job workflow.

    Refuses reads while execution is in progress or before cleanup verification
    publishes the job, and refuses expired logs with HTTP 410.
    """
    run = lookup_run(repo, run_id)
    if attempt_number is not None:
        attempt = run.attempts.filter(attempt_number=attempt_number).first()
    else:
        attempt = run.attempts.order_by("-attempt_number").first()
    if attempt is None:
        raise missing()
    jobs = attempt.jobs.order_by("id")
    if job_pk is not None:
        job = jobs.filter(pk=job_pk).first()
        if job is None:
            raise missing()
    else:
        job = jobs.first()
    if job is None:
        raise Problem(409, "actions_logs_unavailable", "No job exists for this run attempt.")

    now = timezone.now()
    if job.published_at is None:
        raise Problem(
            409,
            "actions_logs_unavailable",
            "Logs are not published until execution cleanup and final checks complete.",
        )
    if job.log_expires_at is not None and now >= job.log_expires_at:
        raise Problem(410, "actions_logs_expired", "Retained logs for this job have expired.")

    source = job.reused_from or job
    latest_claim = source.claims.order_by("-generation").first()
    if latest_claim is None:
        return {
            "run_id": run.pk,
            "attempt_number": attempt.attempt_number,
            "job_id": job.pk,
            "published_at": job.published_at,
            "expires_at": job.log_expires_at,
            "truncated": False,
            "chunks": [],
        }

    chunks = list(
        ActionLogChunk.objects.filter(
            job=source, claim=latest_claim, published=True, purged=False
        ).order_by("seq")
    )
    return {
        "run_id": run.pk,
        "attempt_number": attempt.attempt_number,
        "job_id": job.pk,
        "published_at": job.published_at,
        "expires_at": job.log_expires_at,
        "truncated": any(c.truncated for c in chunks),
        "chunks": [
            {
                "seq": c.seq,
                "phase": c.phase,
                "step_ordinal": c.step_ordinal,
                "line_start": c.line_start,
                "line_count": c.line_count,
                "content": c.content,
                "truncated": c.truncated,
            }
            for c in chunks
        ],
    }
