"""Single-job M2 shell step executor with file commands, masking, conditions, and watchdog."""

import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import actions_runtime
from .client import ControlPlaneError
from .confinement import IsolatedJobWorkspace

RESERVED_ENV_PREFIXES = ("GITHUB_", "RUNNER_", "ACTIONS_")
# Sandbox paths: actions are mounted read-only here and run with the rootfs's measured Node.
ACTION_MOUNT = "/gp-script/action"
NODE_BIN = "/usr/bin/node"
EXPR_RE = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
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


def resolve_expr_value(expr, ctx):
    """Evaluate simple M2 context paths and status functions without host shell evaluation."""
    expr = expr.strip()
    if expr == "true":
        return True
    if expr == "false":
        return False
    if expr == "success()":
        return not ctx["cancelled"] and not ctx["failed"]
    if expr == "failure()":
        return not ctx["cancelled"] and ctx["failed"]
    if expr == "always()":
        return True
    if expr == "cancelled()":
        return bool(ctx["cancelled"])
    if (expr.startswith("'") and expr.endswith("'")) or (expr.startswith('"') and expr.endswith('"')):
        return expr[1:-1]

    for op in ("==", "!="):
        if op in expr:
            lhs, _, rhs = expr.partition(op)
            lv = resolve_expr_value(lhs, ctx)
            rv = resolve_expr_value(rhs, ctx)
            eq = str(lv) == str(rv)
            return eq if op == "==" else not eq

    parts = expr.split(".")
    if len(parts) == 2 and parts[0] == "inputs":
        return ctx["inputs"].get(parts[1], "")
    if len(parts) == 2 and parts[0] == "env":
        return ctx["env"].get(parts[1], "")
    if len(parts) == 2 and parts[0] == "github":
        return ctx["github"].get(parts[1], "")
    if len(parts) == 2 and parts[0] == "runner":
        return ctx["runner"].get(parts[1], "")
    if len(parts) == 4 and parts[0] == "steps" and parts[2] == "outputs":
        return (ctx["steps"].get(parts[1]) or {}).get("outputs", {}).get(parts[3], "")
    if len(parts) == 3 and parts[0] == "steps" and parts[2] in ("outcome", "conclusion"):
        return (ctx["steps"].get(parts[1]) or {}).get(parts[2], "")
    return ""


def interpolate_template(text, ctx):
    if not isinstance(text, str) or "${{" not in text:
        return text

    def _sub(match):
        val = resolve_expr_value(match.group(1), ctx)
        if isinstance(val, bool):
            return "true" if val else "false"
        return str(val)

    return EXPR_RE.sub(_sub, text)


def evaluate_step_condition(if_expr, ctx):
    if if_expr is None or not str(if_expr).strip():
        return not ctx["cancelled"] and not ctx["failed"]
    raw = str(if_expr).strip()
    if raw.startswith("${{") and raw.endswith("}}"):
        raw = raw[3:-2].strip()
    val = resolve_expr_value(raw, ctx)
    if isinstance(val, bool):
        return val
    return bool(val) and str(val).lower() != "false"


def process_log_and_commands(raw_output, masks, *, processor=None):
    """Apply ::add-mask::, annotations, matchers, groups, and mask all recorded secrets in log text."""
    proc = processor or actions_runtime.WorkflowCommandProcessor(masks=masks)
    out = proc.process_output(raw_output)
    masks.update(proc.masks)
    return out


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
        if transfer_token:
            masks.add(transfer_token)

        base_origin = (gateway_url or getattr(client, "base_url", "") or "").rstrip("/")
        repo_slug = plan.get("repository") or ""
        github_ctx = {
            "event_name": plan.get("event_name") or "workflow_dispatch",
            "sha": plan.get("source_commit") or "",
            "ref": plan.get("event_ref") or "",
            "repository": repo_slug,
            "workflow": plan.get("workflow_path") or "",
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
            "failed": False,
            "cancelled": False,
        }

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
                if transfer_token:
                    env_map["ACTIONS_RUNTIME_TOKEN"] = transfer_token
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
            return env_map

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

        def _run_confined(step_ordinal, env_map, timeout, *, script="", shell="bash", argv=None,
                          action_dir=None, working_directory=""):
            current_action["dir"] = action_dir
            return ws.run_shell_step(
                ordinal=step_ordinal,
                shell=shell,
                script=script,
                env=env_map,
                working_directory=working_directory,
                timeout_seconds=timeout,
                argv=argv,
                action_dir=action_dir,
                gateway=gateway_info,
            )

        def _execute_action(step, step_env_base, step_timeout, depth=0):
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

            meta = actions_runtime.load_action_metadata(action_dir)
            runs = meta.get("runs") or {}
            using = str(runs.get("using") or "").lower()

            # Resolve action inputs with defaults
            action_inputs = {}
            for in_name, in_def in (meta.get("inputs") or {}).items():
                if "default" in in_def:
                    action_inputs[in_name] = str(in_def["default"])
            for k, v in (step.get("with_inputs") or {}).items():
                action_inputs[k] = interpolate_template(str(v), ctx)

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
                if pre_rel and evaluate_step_condition(pre_if or "always()", ctx):
                    pre_argv = _entry_argv(pre_rel)
                    if pre_argv is None:
                        return 1, None, "actions_entry_escape: pre\n", {}, False
                    ec, sig, out, cf, canc = _run_confined(
                        step["ordinal"], act_env, step_timeout, argv=pre_argv, action_dir=action_dir
                    )
                    logs_buf.append(out)
                    st_kv, _ = actions_runtime.parse_kv_file_bounded(cf.get("GITHUB_STATE") or "")
                    saved_state.update(st_kv)
                    if ec != 0 or sig is not None or canc:
                        return ec, sig, "".join(logs_buf), cf, canc

                post_rel = runs.get("post")
                post_if = runs.get("post-if") or "always()"

                main_argv = _entry_argv(runs.get("main") or "")
                if main_argv is None:
                    return 1, None, "actions_entry_escape: main\n", {}, False
                for sk, sv in saved_state.items():
                    act_env[f"STATE_{sk}"] = sv
                ec, sig, out, cf, canc = _run_confined(
                    step["ordinal"], act_env, step_timeout, argv=main_argv, action_dir=action_dir
                )
                logs_buf.append(out)
                st_kv, _ = actions_runtime.parse_kv_file_bounded(cf.get("GITHUB_STATE") or "")
                saved_state.update(st_kv)
                for k in merged_cmds:
                    merged_cmds[k] = cf.get(k) or ""

                if post_rel:
                    post_argv = _entry_argv(post_rel)
                    if post_argv is not None:
                        post_stack.append(
                            {
                                "name": f"Post {step['name']}",
                                "step_ordinal": int(step["ordinal"]),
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
                comp_ctx = {
                    **ctx,
                    "inputs": action_inputs,
                    "steps": {},
                    "github": {**ctx["github"], "action_path": ACTION_MOUNT},
                }
                logs_buf = []
                merged_env_lines = []
                merged_path_lines = []
                for sub in runs.get("steps") or []:
                    sub_id = sub.get("id") or ""
                    sub_if = sub.get("if")
                    if not evaluate_step_condition(sub_if, comp_ctx):
                        if sub_id:
                            comp_ctx["steps"][sub_id] = {"outcome": "skipped", "conclusion": "skipped", "outputs": {}}
                        continue
                    if sub.get("uses"):
                        # Nested actions need their own reviewed, digest-bound resolution; running
                        # them unresolved, or skipping them, would misreport the composite's result.
                        logs_buf.append(
                            f"actions_nested_uses_unsupported: {sub.get('uses')!s} inside a composite "
                            "action is not supported yet\n"
                        )
                        return 1, None, "".join(logs_buf), {
                            "GITHUB_ENV": "\n".join(merged_env_lines),
                            "GITHUB_PATH": "\n".join(merged_path_lines),
                            "GITHUB_OUTPUT": "",
                        }, False
                    sub_env = dict(step_env_base)
                    sub_env["GITHUB_ACTION_PATH"] = ACTION_MOUNT
                    for k, v in (sub.get("env") or {}).items():
                        if not k.startswith(RESERVED_ENV_PREFIXES):
                            sub_env[k] = interpolate_template(str(v), comp_ctx)
                    if not sub.get("run"):
                        logs_buf.append("actions_composite_step_invalid: step needs run or uses\n")
                        return 1, None, "".join(logs_buf), {}, False
                    rendered = interpolate_template(sub["run"], comp_ctx)
                    ec, sig, out, cf, canc = _run_confined(
                        step["ordinal"],
                        sub_env,
                        step_timeout,
                        script=rendered,
                        shell=sub.get("shell") or "bash",
                        action_dir=action_dir,
                        working_directory=sub.get("working-directory") or "",
                    )
                    logs_buf.append(out)
                    if cf.get("GITHUB_ENV"):
                        merged_env_lines.append(cf["GITHUB_ENV"])
                    if cf.get("GITHUB_PATH"):
                        merged_path_lines.append(cf["GITHUB_PATH"])
                    sub_out, _ = actions_runtime.parse_kv_file_bounded(cf.get("GITHUB_OUTPUT") or "")
                    if sub_id:
                        ok = ec == 0 and sig is None and not canc
                        comp_ctx["steps"][sub_id] = {
                            "outcome": "success" if ok else "failure",
                            "conclusion": "success" if ok else "failure",
                            "outputs": sub_out,
                        }
                    if ec != 0 or sig is not None or canc:
                        return ec, sig, "".join(logs_buf), {"GITHUB_ENV": "\n".join(merged_env_lines), "GITHUB_PATH": "\n".join(merged_path_lines), "GITHUB_OUTPUT": ""}, canc
                comp_outputs = []
                for out_name, out_def in (meta.get("outputs") or {}).items():
                    val_expr = out_def.get("value") or ""
                    resolved_val = interpolate_template(val_expr, comp_ctx)
                    comp_outputs.append(f"{out_name}={resolved_val}")
                return (
                    0,
                    None,
                    "".join(logs_buf),
                    {
                        "GITHUB_ENV": "\n".join(merged_env_lines),
                        "GITHUB_PATH": "\n".join(merged_path_lines),
                        "GITHUB_OUTPUT": "\n".join(comp_outputs),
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

            if not evaluate_step_condition(step.get("if_expr"), ctx):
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

            step_env = _base_action_env(step.get("env") or {})
            step_limit = float(step.get("timeout_seconds") or effective_job_timeout)
            remaining_for_step = max(0.1, job_deadline - time.monotonic())
            if step.get("uses"):
                exit_code, signal_num, raw_out, cmd_files, was_cancelled = _execute_action(
                    step, step_env, min(step_limit, remaining_for_step)
                )
            else:
                rendered_script = interpolate_template(step["run"], ctx)
                exit_code, signal_num, raw_out, cmd_files, was_cancelled = _run_confined(
                    ordinal,
                    step_env,
                    min(step_limit, remaining_for_step),
                    script=rendered_script,
                    shell=step.get("shell") or "bash",
                    working_directory=step.get("working_directory") or "",
                )

            # Parse file commands (protecting reserved prefixes, supporting multiline & truncation).
            new_env, _ = actions_runtime.parse_kv_file_bounded(cmd_files.get("GITHUB_ENV") or "")
            for k, v in new_env.items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    ctx["env"][k] = v

            step_outputs, _ = actions_runtime.parse_kv_file_bounded(cmd_files.get("GITHUB_OUTPUT") or "")
            for p_line in (cmd_files.get("GITHUB_PATH") or "").splitlines():
                p_line = p_line.strip()
                if p_line and "\0" not in p_line:
                    extra_path_entries.insert(0, p_line)

            proc = cmd_proc
            proc.begin_step()
            masked_log = process_log_and_commands(raw_out, masks, processor=proc)
            for k, v in proc.envs.items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    ctx["env"][k] = v
            step_outputs.update(proc.outputs)
            for p_line in proc.paths:
                if p_line and "\0" not in p_line:
                    extra_path_entries.insert(0, p_line)
            if proc.annotations:
                step_outputs["_annotations"] = proc.annotations
            # `::save-state::` on stdout feeds this step's post hook. It is taken from the job-scoped
            # processor so an active stop-commands token suppresses it like every other command.
            for post_item in post_stack:
                if post_item.get("step_ordinal") == ordinal and proc.states:
                    post_item["state"].update(proc.states)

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
                    "outputs": step_outputs,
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
                conclusion = "success" if step.get("continue_on_error") else "failure"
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
            if not evaluate_step_condition(post_item["post_if"], ctx):
                continue
            post_ordinal += 1
            next_obs("step_start", {"ordinal": post_ordinal, "phase": "post", "name": post_item["name"]})
            post_env = dict(post_item["env"])
            for sk, sv in post_item["state"].items():
                post_env[f"STATE_{sk}"] = sv
            pec, psig, pout, _pcf, pcanc = _run_confined(
                post_ordinal,
                post_env,
                min(float(post_item["timeout"]), max(1.0, job_deadline - time.monotonic())),
                argv=post_item["argv"],
                action_dir=post_item["action_dir"],
            )
            pproc = cmd_proc
            pproc.begin_step()
            pmasked = process_log_and_commands(pout, masks, processor=pproc)
            next_obs(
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
            if pec != 0 or psig is not None:
                ctx["failed"] = True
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
        return next_obs("complete", {"observed_steps": len(plan.get("steps") or [])})
    return {"ok": False, "watchdog_tripped": True, "cleanup_proof": proof}
