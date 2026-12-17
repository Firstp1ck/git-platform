"""Single-job M2 shell step executor with file commands, masking, conditions, and watchdog."""

import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import actions_runtime, expressions
from .client import ControlPlaneError
from .confinement import IsolatedJobWorkspace

RESERVED_ENV_PREFIXES = ("GITHUB_", "RUNNER_", "ACTIONS_")
# Sandbox paths: actions are mounted read-only here and run with the rootfs's measured Node.
ACTION_MOUNT = "/gp-script/action"
NODE_BIN = "/usr/bin/node"
WORKFLOW_CMD_RE = re.compile(r"^::([a-z-]+)(?:\s+([^:]*))?::(.*)$")


def parse_kv_command_file(text):
    """Parse GITHUB_ENV / GITHUB_OUTPUT key=value and multiline heredoc entries."""
    result = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line:
            name, _, delim = line.partition("<<")
            name = name.strip()
            delim = delim.strip()
            i += 1
            buf = []
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            if name and delim:
                result[name] = "\n".join(buf)
        elif "=" in line:
            name, _, val = line.partition("=")
            name = name.strip()
            if name:
                result[name] = val
        i += 1
    return result


class StepExpressionError(Exception):
    """An expression in a step could not be evaluated; the step fails as it does on GitHub."""


CONTEXT_NAMES = ("github", "env", "inputs", "steps", "runner", "matrix", "needs", "strategy", "job", "vars")


def _contexts(ctx, *, with_secrets=False):
    """The expression contexts of `ctx`. `secrets` is offered only where GitHub offers it:
    templates in step fields and job outputs, never conditions."""
    contexts = {name: ctx[name] for name in CONTEXT_NAMES if name in ctx}
    if with_secrets and "secrets" in ctx:
        contexts["secrets"] = ctx["secrets"]
    contexts["job"] = {
        "status": "cancelled" if ctx["cancelled"] else ("failure" if ctx["failed"] else "success")
    }
    return contexts


def _status_functions(ctx):
    return {
        "success": lambda: not ctx["cancelled"] and not ctx["failed"],
        "failure": lambda: not ctx["cancelled"] and ctx["failed"],
        "cancelled": lambda: bool(ctx["cancelled"]),
        "always": lambda: True,
    }


def interpolate_template(text, ctx, *, with_secrets=True):
    """Replace every `${{ }}` span in `text` with its string value."""
    if not isinstance(text, str) or "${{" not in text:
        return text
    try:
        return expressions.interpolate(text, _contexts(ctx, with_secrets=with_secrets), _status_functions(ctx))
    except expressions.ExpressionError as exc:
        raise StepExpressionError(str(exc)) from None


def evaluate_step_condition(if_expr, ctx):
    """Evaluate a step, pre or post `if:` with the implicit `success() &&` rule."""
    try:
        return expressions.evaluate_condition(if_expr, _contexts(ctx), _status_functions(ctx))
    except expressions.ExpressionError as exc:
        raise StepExpressionError(str(exc)) from None


def condition_or_false(if_expr, ctx):
    """Hook conditions whose evaluation error skips the hook instead of failing a step."""
    try:
        return evaluate_step_condition(if_expr, ctx)
    except StepExpressionError:
        return False


def continue_on_error(value, ctx):
    """Evaluate a step's `continue-on-error`, which may be a boolean or an expression."""
    if isinstance(value, bool) or value is None:
        return bool(value)
    try:
        return expressions.truthy(
            expressions.evaluate_template(str(value), _contexts(ctx, with_secrets=True), _status_functions(ctx))
        )
    except expressions.ExpressionError:
        return False


# The completion request carries the outputs plus a small envelope under a 1 MiB body limit.
MAX_JOB_OUTPUTS_JSON_BYTES = 1024 * 1024 - 64 * 1024


# The step_end observation carries the step's file outputs and its log (up to 512 KiB of stdout)
# under the same 1 MiB body limit. Supported UTF-8 in a 128 KiB GITHUB_OUTPUT file encodes to at
# most three times its size. One raw byte encodes to at most six (`\u0001`), so no file of up to
# 64 KiB, which the earlier read limit admitted, exceeds this budget either. It rejects only
# control-character-heavy outputs that would crowd out the log.
MAX_STEP_OUTPUTS_JSON_BYTES = 384 * 1024 + 1024
STEP_OUTPUTS_OVERFLOW_DIAGNOSTIC = (
    f"\n[GITHUB_OUTPUT outputs exceeded {MAX_STEP_OUTPUTS_JSON_BYTES} encoded bytes;"
    " this step's file outputs were discarded]\n"
)


def bounded_file_outputs(text, action_outputs=None):
    """Parse a step's GITHUB_OUTPUT text. Returns `(outputs, overflowed)`: when the outputs would
    encode to more than MAX_STEP_OUTPUTS_JSON_BYTES in the observation they are all discarded."""
    outputs, _ = actions_runtime.parse_kv_file_bounded(text)
    if action_outputs:
        outputs.update(action_outputs)
    if len(json.dumps(outputs, separators=(",", ":"))) > MAX_STEP_OUTPUTS_JSON_BYTES:
        return {}, True
    return outputs, False


def _reveals(value, masks):
    return actions_runtime.SOURCE_TOKEN_RE.search(value) is not None or any(mask and mask in value for mask in masks)


def observed_step_outputs(step_outputs, masks, annotations=None):
    """The copy of a step's outputs sent to the control plane. An output that would reveal a masked
    value is dropped, as GitHub drops such job outputs; later steps still read the real value.
    `annotations` come from the command processor, which masks their text, and travel under
    `_annotations`."""
    observed = {
        name: value
        for name, value in step_outputs.items()
        if name != "_annotations" and not _reveals(name, masks) and not _reveals(str(value), masks)
    }
    if annotations:
        observed["_annotations"] = annotations
    return observed


def evaluate_job_outputs(templates, ctx, masks):
    """Evaluate the job's `outputs:` after its steps; masked or oversized values are dropped."""
    outputs = {}
    budget = MAX_JOB_OUTPUTS_JSON_BYTES
    for name, template in (templates or {}).items():
        try:
            value = interpolate_template(str(template), ctx)
        except StepExpressionError:
            continue
        if actions_runtime.SOURCE_TOKEN_RE.search(name) or _reveals(value, masks):
            # GitHub drops an output that would reveal a secret rather than masking it.
            continue
        # Measured as the client encodes it, since the whole completion request must fit the
        # control plane's 1 MiB JSON body limit.
        size = len(json.dumps(name)) + len(json.dumps(value)) + 2
        if size > budget:
            continue
        budget -= size
        outputs[name] = value
    return outputs


MAX_ENVIRONMENT_URL_CHARS = 512


def evaluate_environment_url(template, ctx, masks):
    """Evaluate `environment.url` after the steps, like job outputs. Returns None when there is
    no template, it fails to evaluate, it would reveal a masked value, or it is too long; the
    control plane checks the scheme and host again."""
    if not isinstance(template, str):
        return None
    try:
        value = interpolate_template(template, ctx, with_secrets=False)
    except StepExpressionError:
        return None
    if not value or len(value) > MAX_ENVIRONMENT_URL_CHARS or _reveals(value, masks):
        return None
    return value


def process_log_and_commands(raw_output, masks, *, processor=None):
    """Apply ::add-mask::, annotations, matchers, groups, and mask all recorded secrets in log text."""
    proc = processor or actions_runtime.WorkflowCommandProcessor(masks=masks)
    out = proc.process_output(raw_output)
    masks.update(proc.masks)
    return out


def composite_context(ctx, action_inputs):
    """The context of a composite action's steps. It has no `secrets`: a composite action reads
    secrets only through its inputs, as on GitHub."""
    return {
        **{name: value for name, value in ctx.items() if name != "secrets"},
        "inputs": action_inputs,
        "steps": {},
        "github": {**ctx["github"], "action_path": ACTION_MOUNT},
    }


def delivered_secrets(grant_info, github_token):
    """The job's `secrets` context: the values its permit delivered, which the control plane limits
    to the names the job reads, plus `GITHUB_TOKEN` as the job token. Malformed entries are
    ignored; a name the job reads but was not delivered evaluates to an empty string."""
    delivered = grant_info.get("secrets")
    values = {}
    if isinstance(delivered, dict):
        for name, value in delivered.items():
            if isinstance(name, str) and isinstance(value, str):
                values[name] = value
    values["GITHUB_TOKEN"] = github_token
    return values


def execute_claimed_job(
    client,
    *,
    claim_info,
    machine_id,
    scope_id,
    scratch_root,
    rootfs_dir=None,
    workspace_factory=IsolatedJobWorkspace,
):
    """Obtain single-use permit, run steps inside isolated workspace with heartbeat watchdog, and tear down."""
    claim_id = claim_info["claim_id"]
    job_digest = claim_info["job_digest"]
    plan = claim_info["plan"]
    limits = plan.get("limits") or {}
    lease_seconds = int(claim_info.get("lease_seconds", 30))
    heartbeat_seconds = int(claim_info.get("heartbeat_seconds", 10))
    setup_timeout = max(1, int(limits.get("setup_timeout_seconds") or 120))
    job_timeout = max(1, int(limits.get("job_timeout_seconds") or 1800))
    run_timeout = max(1, int(limits.get("run_timeout_seconds") or 7200))
    cleanup_timeout = max(1, int(limits.get("cleanup_timeout_seconds") or 60))
    effective_job_timeout = min(job_timeout, run_timeout)

    setup_deadline = time.monotonic() + setup_timeout
    lease_deadline = min(time.monotonic() + lease_seconds, setup_deadline)

    permit = client.request_permit(
        claim_id,
        message_id=f"permit-{claim_id}",
        lease_deadline=lease_deadline,
    )
    permit_id = permit["permit_id"]
    grant_info = permit.get("grants") or {}
    github_token = grant_info.get("github_token") or ""
    transfer_token = grant_info.get("transfer_token") or ""
    # The runtime token lives as long as the job; older servers only issue the transfer token.
    runtime_token = grant_info.get("runtime_token") or transfer_token
    # Present only when the job's permissions grant id-token: write.
    oidc_token = grant_info.get("oidc_token") or ""

    seq = 0

    def next_obs(kind, payload):
        nonlocal seq, lease_deadline
        seq += 1
        res = client.observe(
            claim_id,
            sequence=seq,
            message_id=f"obs-{claim_id}-{seq}-{secrets.token_hex(4)}",
            kind=kind,
            job_digest=job_digest,
            machine_id=machine_id,
            scope_id=scope_id,
            payload=payload,
            lease_deadline=lease_deadline,
        )
        lease_deadline = time.monotonic() + lease_seconds
        return res

    if rootfs_dir is not None:
        ws = workspace_factory(scratch_root, claim_id, scope_id, limits, rootfs_dir=rootfs_dir)
    else:
        ws = workspace_factory(scratch_root, claim_id, scope_id, limits)
    stop_hb = threading.Event()
    watchdog_tripped = threading.Event()
    server_cancelled = threading.Event()
    server_timed_out = threading.Event()

    def _heartbeat_loop():
        nonlocal lease_deadline
        interval = max(1.0, min(float(heartbeat_seconds), lease_seconds / 3.0))
        while not stop_hb.wait(interval):
            try:
                hb = client.heartbeat(
                    claim_id,
                    message_id=f"hb-{claim_id}-{secrets.token_hex(6)}",
                    lease_deadline=lease_deadline,
                )
                lease_deadline = time.monotonic() + lease_seconds
                if hb.get("timed_out"):
                    server_timed_out.set()
                    ws.request_cancel()
                elif hb.get("cancel_requested"):
                    server_cancelled.set()
                    ws.request_cancel()
            except (ControlPlaneError, TimeoutError, OSError):
                watchdog_tripped.set()
                ws.request_cancel()
                return

    hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    hb_thread.start()

    gateway = None
    gateway_url = None
    gateway_info = None
    gateway_dir = None
    action_bundle_root = None
    egress_policy = limits.get("egress_policy") or "deny"
    if egress_policy == "gateway_only" and getattr(client, "base_url", ""):
        gateway = actions_runtime.JobEgressGateway(client.base_url)
        gateway_dir = Path(tempfile.mkdtemp(prefix="gp-act-gw-"))
        os.chmod(gateway_dir, 0o700)
        gateway_url = gateway.start(unix_socket_path=gateway_dir / "gateway.sock")
        gateway_info = {"socket_dir": str(gateway_dir), "port": gateway.port}

    try:
        ack = next_obs("launch_ack", {"permit_id": permit_id})
        job_deadline = time.monotonic() + effective_job_timeout
        if ack.get("timed_out"):
            server_timed_out.set()
            ws.request_cancel()
        elif ack.get("cancel_requested"):
            server_cancelled.set()
            ws.request_cancel()

        job_env = {}
        for k, v in (plan.get("env") or {}).items():
            if not k.startswith(RESERVED_ENV_PREFIXES):
                job_env[k] = str(v)

        extra_path_entries = []
        masks = set()
        if github_token:
            masks.add(github_token)
        for secret in (transfer_token, runtime_token, oidc_token):
            if secret:
                masks.add(secret)
        secret_ctx = delivered_secrets(grant_info, github_token)
        masks.update(value for value in secret_ctx.values() if value)

        base_origin = (gateway_url or getattr(client, "base_url", "") or "").rstrip("/")
        repo_slug = plan.get("repository") or ""
        github_ctx = {
            **(plan.get("github") or {}),
            "event_name": plan.get("event_name") or "workflow_dispatch",
            "sha": plan.get("source_commit") or "",
            "ref": plan.get("event_ref") or "",
            "repository": repo_slug,
            "workflow": plan.get("workflow_name") or plan.get("workflow_path") or "",
            "job": plan.get("job_id") or "",
            "server_url": f"{base_origin}/_actions/git" if base_origin else "",
            "api_url": f"{base_origin}/_actions/api/v3" if base_origin else "",
            "graphql_url": f"{base_origin}/_actions/graphql" if base_origin else "",
            "token": github_token,
        }
        ctx = {
            "inputs": dict(plan.get("inputs") or {}),
            "env": dict(job_env),
            "steps": {},
            "github": github_ctx,
            "runner": {"os": "Linux", "arch": "X64"},
            "matrix": dict(plan.get("matrix") or {}),
            "needs": dict(plan.get("needs") or {}),
            "strategy": dict(plan.get("strategy") or {}),
            "vars": dict(plan.get("vars") or {}),
            "secrets": secret_ctx,
            "failed": False,
            "cancelled": False,
        }
        # Workflow and job `env` values may use the job-level contexts; GitHub offers no `env`,
        # `steps` or `runner` context there. An expression error fails every step that runs, the
        # nearest local equivalent of GitHub failing the job during setup.
        env_contexts = {
            name: ctx[name] for name in ("github", "inputs", "matrix", "needs", "strategy", "vars", "secrets")
        }
        job_env_error = None
        for k, v in list(job_env.items()):
            if "${{" not in v:
                continue
            try:
                job_env[k] = expressions.interpolate(v, env_contexts)
            except expressions.ExpressionError as exc:
                del job_env[k]
                job_env_error = job_env_error or StepExpressionError(f"env.{k}: {exc}")
        ctx["env"] = dict(job_env)

        def _base_action_env(step_env_extra):
            env_map = dict(ctx["env"])
            for k, v in (step_env_extra or {}).items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    env_map[k] = interpolate_template(str(v), ctx)
            if extra_path_entries:
                env_map["PATH"] = ":".join(extra_path_entries) + ":/usr/local/bin:/usr/bin:/bin"
            else:
                env_map.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
            if github_token:
                env_map["GITHUB_TOKEN"] = github_token
            if base_origin:
                env_map["GITHUB_SERVER_URL"] = github_ctx["server_url"]
                env_map["GITHUB_API_URL"] = github_ctx["api_url"]
                env_map["GITHUB_GRAPHQL_URL"] = github_ctx["graphql_url"]
                env_map["ACTIONS_RUNTIME_URL"] = f"{base_origin}/_actions/runtime/"
                env_map["ACTIONS_RESULTS_URL"] = f"{base_origin}/_actions/runtime/"
                # The cache client chooses service v2 only with this flag and a non-GHES server URL.
                env_map["ACTIONS_CACHE_SERVICE_V2"] = "True"
                if runtime_token:
                    env_map["ACTIONS_RUNTIME_TOKEN"] = runtime_token
                if oidc_token:
                    # `@actions/core` appends `&audience=...`, so the URL carries a query already.
                    env_map["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"{base_origin}/_actions/runtime/idtoken?api-version=2.0"
                    env_map["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = oidc_token
                if gateway_url:
                    env_map["HTTP_PROXY"] = gateway_url
                    env_map["HTTPS_PROXY"] = gateway_url
                    env_map["NO_PROXY"] = ""
            env_map["GITHUB_REPOSITORY"] = repo_slug
            env_map["GITHUB_SHA"] = github_ctx["sha"]
            env_map["GITHUB_REF"] = github_ctx["ref"]
            env_map["GITHUB_WORKFLOW"] = github_ctx["workflow"]
            env_map["GITHUB_JOB"] = github_ctx["job"]
            env_map["GITHUB_EVENT_NAME"] = github_ctx["event_name"]
            for env_name, key in (
                ("GITHUB_RUN_ID", "run_id"),
                ("GITHUB_RUN_NUMBER", "run_number"),
                ("GITHUB_RUN_ATTEMPT", "run_attempt"),
                ("GITHUB_ACTOR", "actor"),
                ("GITHUB_REPOSITORY_OWNER", "repository_owner"),
            ):
                if github_ctx.get(key):
                    env_map[env_name] = str(github_ctx[key])
            return env_map

        nested_calls = 0
        post_stack = []
        action_bundle_root = Path(tempfile.mkdtemp(prefix="gp-act-bundles-"))
        current_action = {"dir": None}
        snapshot_seq = [0]

        def _read_command_file(path):
            # Matcher files referenced from inside the sandbox: the running action's read-only copy
            # or the job workspace. Nothing else on the host is readable this way.
            if path.startswith(ACTION_MOUNT + "/") and current_action["dir"] is not None:
                root = Path(current_action["dir"]).resolve()
                target = (root / path[len(ACTION_MOUNT) + 1 :]).resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    return None
                return target.read_text(encoding="utf-8", errors="replace")[:65536]
            reader = getattr(ws, "read_workspace_file", None)
            return reader(path) if reader is not None else None

        cmd_proc = actions_runtime.WorkflowCommandProcessor(masks=masks, file_reader=_read_command_file)
        # The processor also masks each line of a multi-line value; job outputs check these too.
        masks.update(cmd_proc.masks)

        def _remaining_time():
            remaining = job_deadline - time.monotonic()
            if remaining <= 0:
                ws.request_cancel()
            return 0 if ws._cancelled.is_set() else max(0, remaining)

        def _run_confined(step_ordinal, env_map, timeout, *, script="", shell="bash", argv=None,
                          action_dir=None, working_directory=""):
            current_action["dir"] = action_dir
            remaining = _remaining_time()
            if not remaining:
                return 1, None, "actions_execution_cancelled\n", {}, True
            return ws.run_shell_step(
                ordinal=step_ordinal,
                shell=shell,
                script=script,
                env=env_map,
                working_directory=working_directory,
                timeout_seconds=min(timeout, remaining),
                argv=argv,
                action_dir=action_dir,
                gateway=gateway_info,
            )

        def _run_action_process(*args, outputs, state=None, **kwargs):
            # Only masks, annotations, matchers and environment commands span invocations.
            # Consume stdout here while the matcher reader still points at this action.
            ec, sig, raw, files, cancelled = _run_confined(*args, **kwargs)
            cmd_proc.states.clear()
            cmd_proc.outputs.clear()
            log = process_log_and_commands(raw, masks, processor=cmd_proc)
            outputs.update(cmd_proc.outputs)
            if state is not None:
                saved, _ = actions_runtime.parse_kv_file_bounded(files.get("GITHUB_STATE") or "")
                state.update(saved)
                state.update(cmd_proc.states)
            return ec, sig, log, files, cancelled

        def _execute_action(step, step_env_base, step_timeout, caller, outputs, depth=0):
            nonlocal nested_calls
            remaining = _remaining_time()
            if not remaining:
                return 1, None, "actions_execution_cancelled\n", {}, True
            step_timeout = min(step_timeout, remaining)
            if depth > actions_runtime.MAX_COMPOSITE_DEPTH:
                return 1, None, "actions_composite_depth_exceeded\n", {}, False
            action_kind = step.get("action_kind")
            snapshot_seq[0] += 1
            if action_kind == "local":
                rel_dir = step["local_path"]
                expected_sha = step.get("expected_content_sha256") or ""
                snapshot_root = action_bundle_root / f"local_{snapshot_seq[0]}"
                try:
                    ws.export_workspace_dir(rel_dir, snapshot_root / rel_dir)
                    actual_sha = actions_runtime.hash_workspace_action_dir(snapshot_root, rel_dir)
                except (ValueError, OSError, RuntimeError) as err:
                    return 1, None, f"Local action verification failed: {err}\n", {}, False
                if expected_sha and actual_sha != expected_sha:
                    return (
                        1,
                        None,
                        f"actions_local_modified_after_checkout: ./{rel_dir} digest mismatch "
                        f"(expected {expected_sha}, got {actual_sha})\n",
                        {},
                        False,
                    )
                action_dir = (snapshot_root / rel_dir).resolve()
            else:
                resolved = step.get("resolved_action") or {}
                digest_sha = resolved.get("content_sha256") or ""
                dest = action_bundle_root / f"bundle_{snapshot_seq[0]}_{digest_sha[:12]}"
                try:
                    actions_runtime.fetch_verified_bundle(
                        base_origin, transfer_token, digest_sha, dest, timeout=min(15.0, step_timeout)
                    )
                except Exception as err:
                    return 1, None, f"Action bundle verification failed: {err}\n", {}, False
                subpath = resolved.get("subpath") or ""
                action_dir = (dest / subpath).resolve() if subpath else dest.resolve()

            try:
                meta = actions_runtime.load_action_metadata(action_dir)
            except (ValueError, OSError) as exc:
                return 1, None, f"Action metadata failed: {exc}\n", {}, False
            runs = meta.get("runs") or {}
            using = str(runs.get("using") or "").lower()

            # Resolve action inputs with defaults
            action_inputs = {}
            for in_name, in_def in (meta.get("inputs") or {}).items():
                if "default" in in_def:
                    action_inputs[in_name] = str(in_def["default"])
            for k, v in (step.get("with_inputs") or {}).items():
                action_inputs[k] = interpolate_template(str(v), caller)

            def _entry_argv(rel):
                entry = (action_dir / rel).resolve()
                if not rel or not entry.is_relative_to(action_dir) or not entry.is_file():
                    return None
                return [NODE_BIN, f"{ACTION_MOUNT}/{entry.relative_to(action_dir).as_posix()}"]

            if using in ("node20", "node24"):
                act_env = dict(step_env_base)
                act_env["GITHUB_ACTION_PATH"] = ACTION_MOUNT
                for k, v in action_inputs.items():
                    act_env[f"INPUT_{k.replace(' ', '_').upper()}"] = v

                logs_buf = []
                merged_cmds = {"GITHUB_ENV": "", "GITHUB_OUTPUT": "", "GITHUB_PATH": "", "GITHUB_STATE": ""}
                saved_state = {}

                pre_rel = runs.get("pre")
                pre_if = runs.get("pre-if")
                if pre_rel and condition_or_false(pre_if or "always()", caller):
                    pre_argv = _entry_argv(pre_rel)
                    if pre_argv is None:
                        return 1, None, "actions_entry_escape: pre\n", {}, False
                    ec, sig, out, cf, canc = _run_action_process(
                        step["ordinal"], act_env, step_timeout, argv=pre_argv, action_dir=action_dir,
                        outputs=outputs, state=saved_state,
                    )
                    logs_buf.append(out)
                    if ec != 0 or sig is not None or canc:
                        return ec, sig, "".join(logs_buf), cf, canc

                post_rel = runs.get("post")
                post_if = runs.get("post-if") or "always()"

                main_argv = _entry_argv(runs.get("main") or "")
                if main_argv is None:
                    return 1, None, "actions_entry_escape: main\n", {}, False
                for sk, sv in saved_state.items():
                    act_env[f"STATE_{sk}"] = sv
                ec, sig, out, cf, canc = _run_action_process(
                    step["ordinal"], act_env, step_timeout, argv=main_argv, action_dir=action_dir,
                    outputs=outputs, state=saved_state,
                )
                logs_buf.append(out)
                for k in merged_cmds:
                    merged_cmds[k] = cf.get(k) or ""

                if post_rel:
                    post_argv = _entry_argv(post_rel)
                    if post_argv is not None:
                        post_stack.append(
                            {
                                "name": f"Post {step['name']}",
                                "caller": caller,
                                "post_if": post_if,
                                "argv": post_argv,
                                "action_dir": action_dir,
                                "env": dict(act_env),
                                "state": dict(saved_state),
                                "timeout": step_timeout,
                            }
                        )
                return ec, sig, "".join(logs_buf), merged_cmds, canc

            if using == "composite":
                comp_ctx = composite_context(caller, action_inputs)
                comp_ctx["env"] = dict(caller["env"])
                for key in step.get("env") or {}:
                    if not key.startswith(RESERVED_ENV_PREFIXES):
                        comp_ctx["env"][key] = step_env_base[key]
                logs_buf = []
                merged_env_lines = []
                merged_path_lines = []
                for sub in runs.get("steps") or []:
                    sub_id = sub.get("id") or ""
                    sub_if = sub.get("if")
                    try:
                        run_sub = evaluate_step_condition(sub_if, comp_ctx)
                    except StepExpressionError as exc:
                        logs_buf.append(f"actions_expression_error: {exc}\n")
                        return 1, None, "".join(logs_buf), {}, False
                    if not run_sub:
                        if sub_id:
                            comp_ctx["steps"][sub_id] = {"outcome": "skipped", "conclusion": "skipped", "outputs": {}}
                        continue
                    if not _remaining_time():
                        return 1, None, "".join(logs_buf) + "actions_execution_cancelled\n", {}, True
                    sub_env = dict(step_env_base)
                    sub_env["GITHUB_ACTION_PATH"] = ACTION_MOUNT
                    for k, v in (sub.get("env") or {}).items():
                        if not k.startswith(RESERVED_ENV_PREFIXES):
                            sub_env[k] = interpolate_template(str(v), comp_ctx)
                    sub_outputs = {}
                    if sub.get("uses"):
                        uses = sub["uses"]
                        child = actions_runtime.reviewed_child(plan, step, uses)
                        if child is None:
                            logs_buf.append(f"actions_nested_uses_unsupported: {uses} has no reviewed edge\n")
                            return 1, None, "".join(logs_buf), {}, False
                        if nested_calls >= actions_runtime.MAX_NESTED_ACTION_CALLS:
                            return 1, None, "".join(logs_buf) + "actions_nested_call_limit\n", {}, False
                        nested_calls += 1
                        child_step = {
                            **child,
                            "ordinal": step["ordinal"],
                            "name": sub.get("name") or uses,
                            "with_inputs": sub.get("with") or {},
                            "env": sub.get("env") or {},
                        }
                        ec, sig, out, cf, canc = _execute_action(
                            child_step, sub_env, step_timeout, comp_ctx, sub_outputs, depth + 1
                        )
                    elif sub.get("run"):
                        ec, sig, out, cf, canc = _run_action_process(
                            step["ordinal"],
                            sub_env,
                            step_timeout,
                            script=interpolate_template(sub["run"], comp_ctx),
                            shell=sub.get("shell") or "bash",
                            action_dir=action_dir,
                            working_directory=interpolate_template(sub.get("working-directory") or "", comp_ctx),
                            outputs=sub_outputs,
                        )
                    else:
                        logs_buf.append("actions_composite_step_invalid: step needs run or uses\n")
                        return 1, None, "".join(logs_buf), {}, False
                    logs_buf.append(out)
                    if cf.get("GITHUB_ENV"):
                        merged_env_lines.append(cf["GITHUB_ENV"])
                    if cf.get("GITHUB_PATH"):
                        merged_path_lines.append(cf["GITHUB_PATH"])
                    sub_out, overflow = bounded_file_outputs(cf.get("GITHUB_OUTPUT") or "", sub_outputs)
                    if overflow:
                        logs_buf.append(STEP_OUTPUTS_OVERFLOW_DIAGNOSTIC)
                        ec = ec or 1
                    if sub_id:
                        ok = ec == 0 and sig is None and not canc
                        comp_ctx["steps"][sub_id] = {
                            "outcome": "success" if ok else "failure",
                            "conclusion": "success" if ok else "failure",
                            "outputs": sub_out,
                        }
                    if ec != 0 or sig is not None or canc:
                        return ec, sig, "".join(logs_buf), {"GITHUB_ENV": "\n".join(merged_env_lines), "GITHUB_PATH": "\n".join(merged_path_lines), "GITHUB_OUTPUT": ""}, canc
                for out_name, out_def in (meta.get("outputs") or {}).items():
                    val_expr = out_def.get("value") or ""
                    try:
                        resolved_val = interpolate_template(val_expr, comp_ctx)
                    except StepExpressionError:
                        resolved_val = ""
                    outputs[out_name] = actions_runtime.bounded_output_value(resolved_val)
                return (
                    0,
                    None,
                    "".join(logs_buf),
                    {
                        "GITHUB_ENV": "\n".join(merged_env_lines),
                        "GITHUB_PATH": "\n".join(merged_path_lines),
                        "GITHUB_OUTPUT": "",
                    },
                    False,
                )

            return 1, None, f"actions_unsupported_using: {using}\n", {}, False

        for step in plan.get("steps") or []:
            ordinal = int(step["ordinal"])
            step_id = step.get("id") or ""
            remaining_job = job_deadline - time.monotonic()
            if remaining_job <= 0:
                ws.request_cancel()
                if not ctx["failed"] and not server_timed_out.is_set() and not server_cancelled.is_set():
                    # Align with server wall clock so control plane records job_timeout before step_skip.
                    for _ in range(4):
                        try:
                            hb = client.heartbeat(
                                claim_id,
                                message_id=f"hb-{claim_id}-{secrets.token_hex(6)}",
                                lease_deadline=lease_deadline,
                            )
                            if hb.get("timed_out"):
                                server_timed_out.set()
                                break
                            if hb.get("cancel_requested"):
                                server_cancelled.set()
                                break
                        except (ControlPlaneError, TimeoutError, OSError):
                            watchdog_tripped.set()
                            break
                        time.sleep(0.05)

            ctx["cancelled"] = (
                ws._cancelled.is_set()
                or watchdog_tripped.is_set()
                or server_cancelled.is_set()
                or server_timed_out.is_set()
                or remaining_job <= 0
            )

            expr_error = None
            try:
                should_run = evaluate_step_condition(step.get("if_expr"), ctx)
            except StepExpressionError as exc:
                should_run, expr_error = True, exc
            if not should_run:
                next_obs("step_skip", {"ordinal": ordinal, "phase": "main", "name": step["name"]})
                if step_id:
                    ctx["steps"][step_id] = {
                        "outcome": "skipped",
                        "conclusion": "skipped",
                        "outputs": {},
                    }
                continue

            start_res = next_obs(
                "step_start",
                {"ordinal": ordinal, "phase": "main", "step_id": step_id, "name": step["name"]},
            )
            if start_res.get("timed_out"):
                server_timed_out.set()
                ws.request_cancel()
            elif start_res.get("cancel_requested"):
                server_cancelled.set()
                ws.request_cancel()

            cmd_proc.begin_step()
            action_outputs = {}
            try:
                if expr_error is not None:
                    raise expr_error
                if job_env_error is not None:
                    raise job_env_error
                step_env = _base_action_env(step.get("env") or {})
                step_limit = float(step.get("timeout_seconds") or effective_job_timeout)
                remaining_for_step = max(0.1, job_deadline - time.monotonic())
                if step.get("uses"):
                    exit_code, signal_num, raw_out, cmd_files, was_cancelled = _execute_action(
                        step, step_env, min(step_limit, remaining_for_step), ctx, action_outputs
                    )
                else:
                    rendered_script = interpolate_template(step["run"], ctx)
                    exit_code, signal_num, raw_out, cmd_files, was_cancelled = _run_confined(
                        ordinal,
                        step_env,
                        min(step_limit, remaining_for_step),
                        script=rendered_script,
                        shell=step.get("shell") or "bash",
                        working_directory=interpolate_template(step.get("working_directory") or "", ctx),
                    )
            except StepExpressionError as exc:
                exit_code, signal_num, was_cancelled = 1, None, False
                raw_out, cmd_files = f"actions_expression_error: {exc}\n", {}

            # Parse file commands (protecting reserved prefixes, supporting multiline & truncation).
            new_env, _ = actions_runtime.parse_kv_file_bounded(cmd_files.get("GITHUB_ENV") or "")
            for k, v in new_env.items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    ctx["env"][k] = v

            step_outputs, outputs_overflowed = bounded_file_outputs(
                cmd_files.get("GITHUB_OUTPUT") or "", action_outputs
            )
            if outputs_overflowed:
                raw_out += STEP_OUTPUTS_OVERFLOW_DIAGNOSTIC
                if exit_code == 0 and signal_num is None and not was_cancelled:
                    exit_code = 1
            for p_line in (cmd_files.get("GITHUB_PATH") or "").splitlines():
                p_line = p_line.strip()
                if p_line and "\0" not in p_line:
                    extra_path_entries.insert(0, p_line)

            proc = cmd_proc
            if step.get("uses"):
                masked_log = proc.mask_text(raw_out)
            else:
                masked_log = process_log_and_commands(raw_out, masks, processor=proc)
                step_outputs.update(proc.outputs)
            for k, v in proc.envs.items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    ctx["env"][k] = v
            for p_line in proc.paths:
                if p_line and "\0" not in p_line:
                    extra_path_entries.insert(0, p_line)
            # Evaluated before step_end so the control plane records the same conclusion.
            step_continues = (
                not was_cancelled
                and not (exit_code == 0 and signal_num is None)
                and continue_on_error(step.get("continue_on_error"), ctx)
            )
            end_res = next_obs(
                "step_end",
                {
                    "ordinal": ordinal,
                    "phase": "main",
                    "step_id": step_id,
                    "name": step["name"],
                    "exit_code": exit_code,
                    "signal_num": signal_num,
                    "cancelled": was_cancelled,
                    "continue_on_error": step_continues,
                    "outputs": observed_step_outputs(step_outputs, masks, proc.annotations),
                    "log": masked_log,
                },
            )
            if end_res.get("timed_out"):
                server_timed_out.set()
                ws.request_cancel()
            elif end_res.get("cancel_requested"):
                server_cancelled.set()
                ws.request_cancel()

            if was_cancelled:
                ctx["cancelled"] = True
                outcome, conclusion = "cancelled", "cancelled"
            elif exit_code == 0 and signal_num is None:
                outcome, conclusion = "success", "success"
            else:
                outcome = "failure"
                conclusion = "success" if step_continues else "failure"
                if conclusion == "failure":
                    ctx["failed"] = True

            if step_id:
                ctx["steps"][step_id] = {
                    "outcome": outcome,
                    "conclusion": conclusion,
                    "outputs": step_outputs,
                }

        # Run registered JS post hooks in LIFO order even after main failure!
        post_ordinal = 0
        for post_item in reversed(post_stack):
            if ctx["cancelled"] or not _remaining_time():
                break
            post_ctx = {**post_item["caller"], "failed": ctx["failed"], "cancelled": ctx["cancelled"]}
            if not condition_or_false(post_item["post_if"], post_ctx):
                continue
            post_ordinal += 1
            start = next_obs("step_start", {"ordinal": post_ordinal, "phase": "post", "name": post_item["name"]})
            if start.get("cancel_requested") or start.get("timed_out"):
                ws.request_cancel()
            post_env = dict(post_item["env"])
            for sk, sv in post_item["state"].items():
                post_env[f"STATE_{sk}"] = sv
            pec, psig, pout, _pcf, pcanc = _run_confined(
                post_ordinal,
                post_env,
                post_item["timeout"],
                argv=post_item["argv"],
                action_dir=post_item["action_dir"],
            )
            pproc = cmd_proc
            pproc.begin_step()
            pmasked = process_log_and_commands(pout, masks, processor=pproc)
            end = next_obs(
                "step_end",
                {
                    "ordinal": post_ordinal,
                    "phase": "post",
                    "name": post_item["name"],
                    "exit_code": pec,
                    "signal_num": psig,
                    "cancelled": pcanc,
                    "outputs": {"_annotations": pproc.annotations} if pproc.annotations else {},
                    "log": pmasked,
                },
            )
            if pcanc or end.get("cancel_requested") or end.get("timed_out"):
                ws.request_cancel()
                break
            if pec != 0 or psig is not None:
                ctx["failed"] = True
        job_outputs = evaluate_job_outputs(plan.get("job_outputs"), ctx, masks)
        environment_url = evaluate_environment_url(plan.get("environment_url"), ctx, masks)
    finally:
        if gateway is not None:
            gateway.stop()
        if action_bundle_root is not None:
            shutil.rmtree(action_bundle_root, ignore_errors=True)
        if gateway_dir is not None:
            shutil.rmtree(gateway_dir, ignore_errors=True)
        stop_hb.set()
        hb_thread.join(timeout=3)
        proof = ws.teardown(timeout_seconds=cleanup_timeout)

    if not watchdog_tripped.is_set():
        next_obs("cleanup_proof", proof)
        completion = {"observed_steps": len(plan.get("steps") or []), "job_outputs": job_outputs}
        if environment_url is not None:
            completion["environment_url"] = environment_url
        return next_obs("complete", completion)
    return {"ok": False, "watchdog_tripped": True, "cleanup_proof": proof}
