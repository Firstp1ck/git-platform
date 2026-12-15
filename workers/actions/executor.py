"""Single-job M2 shell step executor with file commands, masking, conditions, and watchdog."""

import re
import secrets
import threading
import time

from .client import ControlPlaneError
from .confinement import IsolatedJobWorkspace

RESERVED_ENV_PREFIXES = ("GITHUB_", "RUNNER_", "ACTIONS_")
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


def process_log_and_commands(raw_output, masks):
    """Apply ::add-mask:: (suppressing the mask line) and mask all recorded secrets in log text."""
    rendered = []
    for line in raw_output.splitlines():
        m = WORKFLOW_CMD_RE.match(line)
        if m:
            cmd = m.group(1)
            val = m.group(3)
            if cmd == "add-mask":
                if val:
                    masks.add(val)
                continue
        masked_line = line
        for secret in sorted(masks, key=len, reverse=True):
            if secret:
                masked_line = masked_line.replace(secret, "***")
        rendered.append(masked_line)
    return ("\n".join(rendered) + ("\n" if raw_output.endswith("\n") else "")) if rendered else ""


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
        ctx = {
            "inputs": dict(plan.get("inputs") or {}),
            "env": dict(job_env),
            "steps": {},
            "github": {
                "event_name": "workflow_dispatch",
                "sha": plan.get("source_commit") or "",
                "workflow": plan.get("workflow_path") or "",
                "job": plan.get("job_id") or "",
            },
            "runner": {"os": "Linux", "arch": "X64"},
            "failed": False,
            "cancelled": False,
        }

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

            step_env = dict(ctx["env"])
            for k, v in (step.get("env") or {}).items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    step_env[k] = interpolate_template(str(v), ctx)
            if extra_path_entries:
                step_env["PATH"] = ":".join(extra_path_entries) + ":/usr/local/bin:/usr/bin:/bin"

            rendered_script = interpolate_template(step["run"], ctx)
            step_limit = float(step.get("timeout_seconds") or effective_job_timeout)
            remaining_for_step = max(0.1, job_deadline - time.monotonic())
            exit_code, signal_num, raw_out, cmd_files, was_cancelled = ws.run_shell_step(
                ordinal=ordinal,
                shell=step.get("shell") or "bash",
                script=rendered_script,
                env=step_env,
                working_directory=step.get("working_directory") or "",
                timeout_seconds=min(step_limit, remaining_for_step),
            )

            # Parse file commands (protecting reserved prefixes).
            new_env = parse_kv_command_file(cmd_files.get("GITHUB_ENV") or "")
            for k, v in new_env.items():
                if not k.startswith(RESERVED_ENV_PREFIXES):
                    ctx["env"][k] = v

            step_outputs = parse_kv_command_file(cmd_files.get("GITHUB_OUTPUT") or "")
            for p_line in (cmd_files.get("GITHUB_PATH") or "").splitlines():
                p_line = p_line.strip()
                if p_line and "\0" not in p_line:
                    extra_path_entries.insert(0, p_line)

            masked_log = process_log_and_commands(raw_out, masks)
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
    finally:
        stop_hb.set()
        hb_thread.join(timeout=3)
        proof = ws.teardown(timeout_seconds=cleanup_timeout)

    if not watchdog_tripped.is_set():
        next_obs("cleanup_proof", proof)
        return next_obs("complete", {"observed_steps": len(plan.get("steps") or [])})
    return {"ok": False, "watchdog_tripped": True, "cleanup_proof": proof}
