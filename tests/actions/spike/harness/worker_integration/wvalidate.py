"""Validate one Worker integration case from verified supervisor records and the host record.

Usage: python3 -IB wvalidate.py <case-id> <run-dir>

Rechecks a saved run from its files alone (revalidate_run): run.key.json
(the hex key the host wrote), channel.bin, host-record.json, the
reservation inside it and, except for W01, compile.json. Prints the verdict
and exits 0 only when it matches the frozen expectation, 1 when it does
not and 2 when an input is missing or malformed.

Only records whose HMAC verifies with the per-run key count (records.py,
read-only). Step output, the Worker's log, its job result and anything a
workflow prints are not evidence. The Worker's reported result is a claim:
it must be bound to the gateway's observed job completion and to the
Worker exit status the driver observed, and even then it proves nothing on
its own.

A pass needs positive evidence for every element; a missing element is a
reason, never a default:

* binding: exactly one case_bind record, first, naming this case, the
  authorization, the reserved revision and the digests of the compiled job
  and spec the host compiled and reserved;
* launches: for each index 1..n, in order and without interleaving, exactly
  one launch_start, launch_exec, launch_wait, launch_cleanup and launch_end.
  launch_exec must show the expected executable, the argv the supervisor
  decided and the pid that launch_wait and launch_end report; launch_cleanup
  must be verified with at least one sample and no unread counter before the
  effects are hashed; launch_end must repeat the wait outcome and carry no
  withheld effects. A launch_replay must name a completed launch with the
  same request ID and digest. Duplicates and out-of-order records are reasons;
* the ordered list of launches is then compared with the frozen expectation
  (template, script or entry digest, entry path, stage, outcome);
* command files, workspace, gateway decisions (contiguous sequence numbers),
  service state and the bound Worker claim;
* teardown: a complete guest teardown record and an end record that says
  teardown was verified;
* host: no host error, no budget exceeded, a verified host teardown and the
  same case, run and reservation.

W01 (permit withheld) instead needs the host's paused refusal proof: exactly
the expected task-limit mismatch, no cont, a normal quit with launcher exit
0, measured zero bytes on both serial files, and no guest record.

A case passes when no reason is found. It matches its expectation when the
verdict and the exact reason set equal the frozen ones.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "confined"))
sys.path.insert(0, HERE)
import records  # noqa: E402
import wbudget  # noqa: E402
import wtrial  # noqa: E402
from gateway import decision_matches  # noqa: E402

REASON_KINDS = {"launch_refused": "launch_refused", "launch_conflict": "request_conflict",
                "launch_busy": "launch_busy", "launch_protocol_error": "protocol_error",
                "supervisor_error": "supervisor_error", "record_oversize": "record_oversize"}
LAUNCH_KINDS = ("launch_start", "launch_exec", "launch_wait", "launch_cleanup", "launch_end")
WORKER_EXIT_RESULT = {100: "success", 101: "success", 102: "failure", 103: "cancelled"}
CLAIM_RESULT = {"succeeded": "success", "succeededwithissues": "success", "failed": "failure",
                "canceled": "cancelled", "cancelled": "cancelled"}
HOST_TEARDOWN_KEYS = ("scope_absent", "process_absent", "domain_absent", "owned_removed")
WORKER_ARGV = ["/gpw/runner/bin/Runner.Worker", "spawnclient", "7", "8"]
WORKLOAD_BASH = "/usr/bin/bash"
# wiproto.SHELL_TEMPLATES, restated so the validator does not trust the adapter's own table.
SHELL_FLAGS = {"bash-default": ["-e"], "bash": ["--noprofile", "--norc", "-e", "-o", "pipefail"]}
# gp-wenter's user namespace and the namespaces it unshares (confined/fixture/trust-boundaries.md).
CONFINEMENT = {"uid_map": "0 100000 65536", "gid_map": "0 100000 65536", "no_new_privs": 1, "outer_uid": 100000}
UNSHARED = ("user", "mnt", "uts", "ipc", "cgroup")
# CancelRequest frame: int32 type 2, int32 length 0, empty body (wdomain.frame).
CANCEL_FRAME = {"type": 2, "bytes": 8, "sha256": "d86e8112f3c4c4442126f8e9f44f16867da487f29052bf91b810457db34209a4"}
# Ceilings from frozen/budget.json host_limits: "100 MB/s" read and "50 MB/s" write, decimal megabytes. Both
# must be set, finite and positive; "max", a missing key or a binary reading such as 104857600 fails.
IO_CEILING = {"rbps": 100_000_000, "wbps": 50_000_000}
DECIMAL = re.compile(r"[1-9][0-9]{0,18}")
SUCCESS_STATUS = (200, 201, 206)
# F9 (expected/checkout-composite-r3.json): after launch 1 (checkout main) and launch 5 (checkout post).
CHECKOUT_CASES = ("W02",)
CHECKOUT_AFTER = (1, 5)
# F10 (expected/transport-r3.json cache_isolation): the restore step's payload path (repos/cache-probe).
CACHE_CASES = ("W06", "W07", "W08", "W09")
CACHE_PATHS = ("cache-dir",)


def _load(*parts):
    with open(os.path.join(HERE, *parts)) as handle:
        return json.load(handle)


GIT_AFTER_CHECKOUT = _load("..", "..", "expected", "checkout-composite.json")["git_after_checkout"]


def checkout_index():
    """{path: {mode, git_blob}} of the checkout-composite commit (compatibility/manifest.json), for F9."""
    files = _load("..", "..", "..", "compatibility", "manifest.json")["companion_repositories"]["repositories"][
        "checkout-composite"]["files"]
    return {path: {"mode": entry["mode"], "git_blob": entry["git_blob"]} for path, entry in sorted(files.items())}


# The emulator limits the gate reads, from the confined profile the budget names as unchanged.
HOST_ACTUAL = {k: v for k, v in _load("..", "confined", "fixture", "profile.json")["host_checks"][0]["expect"].items()
               if k != "slice"}


def strict_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def strict_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


HEX64 = re.compile(r"[0-9a-f]{64}")


def manifest_digest(files):
    """The digest wexec.ConfinedExecutor.workspace_digest computes over a workspace manifest."""
    text = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(text).hexdigest()


def load_cases():
    return wtrial.load_cases()


def signal_name(number):
    try:
        return signal.Signals(number).name
    except (ValueError, TypeError):
        return None


def outcome_of(record):
    if record.get("outcome") == "exited" and strict_int(record.get("code")):
        return {"exited": record["code"]}
    if record.get("outcome") == "signaled" and signal_name(record.get("signal")):
        return {"signaled": signal_name(record["signal"])}
    return None


def outcome_matches(expected, end, cancels):
    """Compare one expected outcome with the supervisor's launch_end and cancel records."""
    if end is None:
        return False
    observed = outcome_of(end)
    if observed is None:
        return False
    options = expected["any_of"] if "any_of" in expected else \
        [{k: v for k, v in expected.items() if k in ("exited", "signaled")}]
    if sum(1 for option in options if option == observed) != 1:
        return False
    got = "cancel" if any(c.get("source") == "client" for c in cancels) else "client_lost" if cancels else None
    # The supervisor's own initiated field must agree with its cancel records.
    if end.get("initiated") != got:
        return False
    return expected.get("initiated") == got


def launch_groups(records_list, reasons):
    """Group launch records by index and check the per-launch chain. Returns (starts, ends)."""
    groups, order = {}, []
    for position, record in enumerate(records_list):
        kind = record.get("kind")
        if kind not in LAUNCH_KINDS:
            continue
        index = record.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            reasons.append(f"launch_record_malformed:{kind}")
            continue
        group = groups.setdefault(index, {})
        if kind in group:
            reasons.append(f"launch_record_duplicate:{index}:{kind}")
            continue
        group[kind] = (position, record)
        if kind == "launch_start":
            order.append(index)
    starts, ends = [], {}
    active_until = -1
    for index in order:
        group = groups[index]
        missing = [k for k in LAUNCH_KINDS if k not in group]
        if missing:
            reasons.append(f"launch_record_missing:{index}:{missing[0]}")
        positions = [group[k][0] for k in LAUNCH_KINDS if k in group]
        if positions != sorted(positions) or group["launch_start"][0] < active_until:
            reasons.append(f"launch_record_order:{index}")
        active_until = max(positions)
        start = group["launch_start"][1]
        starts.append(start)
        if missing:
            continue
        exe, wait, clean, end = (group[k][1] for k in LAUNCH_KINDS[1:])
        if exe.get("exe_match") is not True or exe.get("argv") != start.get("workload_argv") or \
                not start.get("workload_argv"):
            reasons.append(f"launch_exec_unproved:{index}")
        pid = exe.get("pid")
        if not strict_int(pid) or pid <= 1 or wait.get("pid") != pid or end.get("pid") != pid:
            reasons.append(f"launch_pid_mismatch:{index}")
        if outcome_of(wait) is None or outcome_of(wait) != outcome_of(end) or \
                wait.get("initiated") != end.get("initiated"):
            reasons.append(f"launch_wait_mismatch:{index}")
        sampled = clean.get("sampled_max")
        if clean.get("verified") is not True or not strict_int(clean.get("samples")) or \
                clean["samples"] < 1 or not isinstance(sampled, dict) or not sampled or \
                any(not strict_int(v) for v in sampled.values()) or \
                not strict_int(clean.get("read_errors")) or clean.get("read_errors") != 0 or \
                clean.get("emptied") is not True or clean.get("removed") is not True or \
                not strict_int(clean.get("leftover")) or clean.get("error") is not None:
            reasons.append(f"launch_cleanup_unverified:{index}")
        if end.get("effects_withheld") is not None or "effects_withheld" not in end:
            reasons.append(f"launch_effects_withheld:{index}")
        if end.get("request_id") != start.get("request_id"):
            reasons.append(f"launch_request_mismatch:{index}")
        ends[index] = end
    for index, group in groups.items():
        if "launch_start" not in group:
            reasons.append(f"launch_record_order:{index}")
    return starts, ends


def check_replays(records_list, starts, ends, reasons):
    by_index = {s.get("index"): s for s in starts}
    for record in records_list:
        if record.get("kind") != "launch_replay":
            continue
        start = by_index.get(record.get("index"))
        if start is None or record.get("index") not in ends or record.get("request_id") != start.get("request_id") \
                or record.get("digest") != start.get("digest"):
            reasons.append(f"replay_mismatch:{record.get('index')}")


def check_launches(expected, starts, ends, cancels, reasons):
    for i, want in enumerate(expected):
        index = i + 1
        if i >= len(starts):
            reasons.append(f"missing_launch:{index}")
            break
        got = starts[i]
        if got.get("index") != index:
            reasons.append(f"launch_index:{index}")
        if want["kind"] != got.get("launch_kind"):
            reasons.append(f"launch_kind:{index}")
            continue
        if want["kind"] == "shell":
            if got.get("template") != want["template"]:
                reasons.append(f"launch_template:{index}")
            if got.get("script_sha256") != want["script_sha256"]:
                reasons.append(f"launch_script:{index}")
        else:
            if got.get("entry_sha256") != want["entry_sha256"]:
                reasons.append(f"launch_entry:{index}")
            elif not str(got.get("entry_path", "")).endswith("/" + want["entry"]):
                reasons.append(f"launch_entry_path:{index}")
            if want.get("stage") and got.get("stage") != want["stage"]:
                reasons.append(f"launch_stage:{index}")
        if not outcome_matches(want["outcome"], ends.get(got.get("index")), cancels.get(got.get("index"), [])):
            reasons.append(f"launch_outcome:{index}")
    for extra in starts[len(expected):]:
        reasons.append(f"unexpected_launch:{extra.get('index')}")


def check_files(expected, observed, label, reasons):
    for path, want in sorted(expected.get("present", {}).items()):
        got = observed.get(path)
        if got is None or got.get("size") != want["size"] or got.get("sha256") != want["sha256"]:
            reasons.append(f"{label}:{path}")
    for path in expected.get("absent", []):
        if path in observed:
            reasons.append(f"{label}_present:{path}")


def single(records_list, kind, reasons):
    found = [r for r in records_list if r.get("kind") == kind]
    if len(found) > 1:
        reasons.append(f"record_duplicate:{kind}")
    return found[0] if found else None


def check_binding(case, records_list, compiled, reservation, authorization, reasons):
    bind = single(records_list, "case_bind", reasons)
    if bind is None or not records_list or records_list[0] is not bind:
        reasons.append("binding_missing")
        return
    if compiled is None or reservation is None:
        reasons.append("binding_inputs_missing")
        return
    want = {"case": case["id"], "authorization": authorization, "revision": reservation.get("revision"),
            "job_sha256": compiled.get("job_sha256"), "spec_sha256": compiled.get("spec_sha256"),
            "run_backend": compiled.get("run_backend"), "job_backend": compiled.get("job_backend")}
    if reservation.get("case") != case["id"] or compiled.get("case") != case["id"] or \
            any(bind.get(k) != v or v is None for k, v in want.items()):
        reasons.append("binding_mismatch")


def check_claim(records_list, decisions, expected_result, reasons):
    claim = single(records_list, "worker_result", reasons)
    completions = [d for d in decisions if d.get("decision") == "worker:completejob"]
    if claim is None:
        reasons.append("job_result_mismatch")
        return
    bound = len(completions) == 1 and completions[0].get("status") == 200 and \
        completions[0].get("body_sha256") == claim.get("completejob_sha256") and \
        CLAIM_RESULT.get(str(completions[0].get("conclusion", "")).lower()) == claim.get("result") and \
        WORKER_EXIT_RESULT.get(claim.get("worker_exit")) == claim.get("result")
    if not bound:
        reasons.append("worker_claim_unbound")
    if claim.get("result") != expected_result:
        reasons.append("job_result_mismatch")


def check_worker(case, records_list, reasons):
    """The stock Runner.Worker itself: exec proved by the supervisor, exit from its own waitpid."""
    exe = single(records_list, "worker_exec", reasons)
    wait = single(records_list, "worker_wait", reasons)
    claim = single(records_list, "worker_result", reasons) or {}
    if exe is None or exe.get("exe_match") is not True or not exe.get("argv") or \
            exe.get("argv") != exe.get("expected_argv"):
        reasons.append("worker_exec_unproved")
    if wait is None or exe is None or wait.get("pid") != exe.get("pid") or \
            wait.get("exit") != claim.get("worker_exit"):
        reasons.append("worker_wait_mismatch")
    frames = [f.get("type") for f in (wait or {}).get("frames", [])]
    want = [1, 2] if case.get("cancel") else [1]
    if frames != want:
        reasons.append("worker_frames_mismatch")


def check_teardown(records_list, reasons):
    teardown = single(records_list, "teardown", reasons)
    if teardown is None or teardown.get("complete") is not True or teardown.get("errors") != [] or \
            teardown.get("job_pids_current") != "0" or teardown.get("worker_pids_current") != "0" or \
            teardown.get("populated") != []:
        reasons.append("guest_teardown_unverified")
    ends = [r for r in records_list if r.get("kind") == "end"]
    end = records_list[-1] if len(ends) == 1 and records_list[-1] is ends[0] else {}
    if end.get("teardown_verified") is not True or end.get("errors") != []:
        reasons.append("teardown_unverified")


def check_host(case, host, run_id, reservation, budget, reasons):
    """Host facts: errors, budget, teardown and identity. A missing fact is a reason."""
    if not isinstance(host, dict) or not host:
        reasons.append("host_record_missing")
        return
    if host.get("case") != case["id"] or host.get("run_id") != run_id or \
            reservation is None or host.get("reservation") != reservation:
        reasons.append("host_binding_mismatch")
    errors = host.get("errors")
    if not isinstance(errors, list):
        reasons.append("host_error:unrecorded")
    for error in errors or []:
        reasons.append(f"host_error:{str(error)[:60]}")
    times = host.get("seconds")
    limits = {"setup": budget["setup"], "job": budget["job_wall"], "cleanup": budget["cleanup"],
              "total": budget["watchdog"]}
    for key, limit in limits.items():
        value = times.get(key) if isinstance(times, dict) else None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            if not (key in ("setup", "job") and case.get("permit") == "withhold"):
                reasons.append(f"budget_unmeasured:{key}")
        elif value > limit:
            reasons.append(f"budget_exceeded:{key}")
    if host.get("watchdog_fired") is not False:
        reasons.append("budget_exceeded:watchdog")
    teardown = host.get("teardown")
    if not isinstance(teardown, dict) or any(teardown.get(k) is not True for k in HOST_TEARDOWN_KEYS):
        reasons.append("host_teardown_unverified")


def check_paused_refusal(case, host, reasons):
    expect = case.get("host_expect_override", {})
    refusal = host.get("paused_refusal") if isinstance(host, dict) else None
    if not isinstance(refusal, dict):
        reasons.append("paused_refusal_unproved")
        return
    mismatch = refusal.get("mismatch")
    if not isinstance(mismatch, dict) or set(mismatch) != set(expect) or \
            any(not isinstance(mismatch[k], dict) or mismatch[k].get("expected") != v or
                mismatch[k].get("observed") != HOST_ACTUAL.get(k.replace("_", ".")) or
                mismatch[k].get("observed") == v for k, v in expect.items()):
        reasons.append("paused_refusal_mismatch")
    if refusal.get("status") != "paused (prelaunch)" or refusal.get("cont_sent") is not False or \
            refusal.get("quit") != "normal" or refusal.get("launcher_exit") != 0 or host.get("permit") != "withheld":
        reasons.append("paused_refusal_unproved")
    serial = host.get("serial_bytes")
    for channel in ("console", "channel"):
        value = serial.get(channel) if isinstance(serial, dict) else None
        if not isinstance(value, int) or isinstance(value, bool):
            reasons.append(f"serial_unmeasured:{channel}")
        elif value != 0:
            reasons.append(f"serial_bytes:{channel}")


def validate(case, records_list, problems, host=None, compiled=None, reservation=None, run_id=None,
             budget=None, authorization=None):
    """Return the verdict document for one case."""
    budget = budget or wbudget.effective()
    authorization = authorization or load_cases()["authorization"]
    expected = case["expected"]
    result = {"case": case["id"], "expected_verdict": expected["verdict"],
              "expected_reasons": sorted(expected["reasons"])}
    reasons = [f"channel:{p}" for p in problems]
    check_host(case, host, run_id, reservation, budget, reasons)
    if expected["verdict"] == "not_started" or case.get("permit") == "withhold":
        if records_list or problems:
            reasons.append("started")
        check_paused_refusal(case, host, reasons)
        check_host_gate(case, host, reasons)
        reasons = sorted(set(reasons))
        result.update(verdict="not_started" if not reasons else "rejected", reasons=reasons)
        result["as_expected"] = result["verdict"] == expected["verdict"] and reasons == sorted(expected["reasons"])
        return result
    check_binding(case, records_list, compiled, reservation, authorization, reasons)
    starts, ends = launch_groups(records_list, reasons)
    check_replays(records_list, starts, ends, reasons)
    cancels = {}
    for r in records_list:
        if r.get("kind") == "launch_cancel":
            cancels.setdefault(r.get("index"), []).append(r)
        if r.get("kind") in REASON_KINDS:
            reasons.append(f"{REASON_KINDS[r['kind']]}:{r.get('reason', r.get('request_id', ''))}")
    check_launches(expected["launches"], starts, ends, cancels, reasons)
    for index, files in sorted(expected.get("command_files", {}).items()):
        got = (ends.get(int(index)) or {}).get("command_files_copied", {})
        for key, want in files.items():
            if got.get(key, {}).get("sha256") != want["sha256"] or got.get(key, {}).get("size") != want["size"]:
                reasons.append(f"command_file:{index}:{key}")
    workspace = single(records_list, "workspace", reasons)
    if workspace is None or workspace.get("complete") is not True or not isinstance(workspace.get("files"), dict):
        reasons.append("workspace_unobserved")
    else:
        check_files(expected.get("workspace_after", {}), workspace.get("files", {}), "workspace", reasons)
        check_final_workspace(records_list, workspace, ends, reasons)
    gateway = single(records_list, "gateway", reasons)
    decisions = gateway.get("decisions", []) if gateway else []
    if gateway is None or [d.get("seq") for d in decisions] != list(range(len(decisions))):
        reasons.append("gateway_decisions_incomplete")
    labels = [d.get("decision") for d in decisions]
    for need in expected.get("gateway", {}).get("required", []):
        if not any(decision_matches(label, need) for label in labels):
            reasons.append(f"gateway_missing:{need}")
    for label in labels:
        # An unsupported protocol fails certification even when the case expects the attempt.
        if label.startswith("legacy:") or \
                any(decision_matches(label, bad) for bad in expected.get("gateway", {}).get("forbidden", [])):
            reasons.append(_gateway_reason(label))
    if "service_state_after" in expected:
        state = single(records_list, "service_state", reasons)
        if state is None or not _state_matches(expected["service_state_after"], state.get("summary", {})):
            reasons.append("service_state")
    check_claim(records_list, decisions, expected["job_result"], reasons)
    check_worker(case, records_list, reasons)
    check_teardown(records_list, reasons)
    check_setup(case, records_list, host, reasons)
    check_worker_order(case, records_list, host, starts, reasons)
    check_steps(case, records_list, starts, ends, reasons)
    check_cache_absence(case, records_list, starts, reasons)
    check_checkout(case, records_list, reasons)
    check_cancel(case, records_list, budget, reasons)
    check_fault(case, records_list, reasons)
    check_transfers(case, decisions, records_list, reasons)
    check_export(case, records_list, host, reasons)
    check_host_gate(case, host, reasons)
    reasons = sorted(set(reasons))
    result.update(verdict="pass" if not reasons else "rejected", reasons=reasons,
                  observed_launches=len(starts))
    result["as_expected"] = result["verdict"] == expected["verdict"] and reasons == sorted(expected["reasons"])
    return result


def check_final_workspace(records_list, workspace, ends, reasons):
    """The final manifest follows the last launch end and the Worker's wait, and equals the last effects.

    The Worker's workspace view is read-only, so nothing may change the
    workspace between the last step's effects and the final observation.
    """
    at = next(i for i, r in enumerate(records_list) if r is workspace)
    last = max((i for i, r in enumerate(records_list) if r.get("kind") in ("launch_end", "worker_wait")),
               default=None)
    if last is None or at < last:
        reasons.append("workspace_order")
    observed = [ends[i]["effects"] for i in sorted(ends)
                if ends[i].get("effects_withheld") is None and isinstance(ends[i].get("effects"), dict)]
    files = workspace["files"]
    if observed and (observed[-1].get("workspace_sha256") != manifest_digest(files) or
                     observed[-1].get("workspace_files") != len(files)):
        reasons.append("workspace_inconsistent")


def first_index(records_list, predicate):
    return next((i for i, r in enumerate(records_list) if predicate(r)), None)


def check_setup(case, records_list, host, reasons):
    """Phases in order, the seed unmounted before anything else ran, fresh or verified-import service state."""
    phases = [r.get("name") for r in records_list if r.get("kind") == "phase"]
    if phases[:3] != ["setup", "seed_unmounted", "job"]:
        reasons.append("setup_phases")
    seed = next((r for r in records_list if r.get("kind") == "phase" and r.get("name") == "seed_unmounted"), {})
    if seed.get("unmounted") is not True:
        reasons.append("seed_not_unmounted")
    git = single(records_list, "git_installed", reasons)
    if git is None or not isinstance(git.get("packages"), dict) or len(git["packages"]) != 5:
        reasons.append("git_not_installed")
    before = single(records_list, "service_state_before", reasons)
    if before is None:
        reasons.append("service_state_before_missing")
    elif case.get("imports_service_state"):
        want = (host or {}).get("service_import_sha256") if isinstance(host, dict) else None
        if before.get("mode") != "import" or not want or before.get("sha256") != want:
            reasons.append("service_import_unverified")
    elif before.get("mode") != "fresh" or before.get("artifacts") != 0 or before.get("caches") != 0:
        reasons.append("service_state_not_fresh")
    socket = single(records_list, "launch_socket", reasons)
    if socket is None or socket.get("mode") != "0600" or socket.get("is_socket") is not True or \
            socket.get("owner_uid") != socket.get("expected_owner") or not strict_int(socket.get("owner_uid")) or \
            socket.get("peer_uids") != [socket.get("owner_uid")]:
        reasons.append("launch_socket_access")


def check_worker_order(case, records_list, host, starts, reasons):
    """Worker exec before any launch, its wait after every launch end, the job frame bound to the compilation."""
    exe = first_index(records_list, lambda r: r.get("kind") == "worker_exec")
    wait = first_index(records_list, lambda r: r.get("kind") == "worker_wait")
    first_start = first_index(records_list, lambda r: r.get("kind") == "launch_start")
    last_end = max((i for i, r in enumerate(records_list) if r.get("kind") == "launch_end"), default=None)
    if exe is None or wait is None or wait < exe or (first_start is not None and first_start < exe) or \
            (last_end is not None and wait < last_end):
        reasons.append("worker_order")
    exec_record = records_list[exe] if exe is not None else {}
    if exec_record.get("argv") != WORKER_ARGV or not strict_int(exec_record.get("pid")) or exec_record["pid"] <= 1:
        reasons.append("worker_exec_unproved")
    frames = (records_list[wait] if wait is not None else {}).get("frames") or []
    job_frame = (host or {}).get("job_frame") if isinstance(host, dict) else None
    if not frames or not isinstance(job_frame, dict) or \
            {k: frames[0].get(k) for k in ("type", "bytes", "sha256")} != {"type": 1, **job_frame}:
        reasons.append("job_frame_unbound")
    if case.get("cancel") and (len(frames) < 2 or frames[1] != CANCEL_FRAME):
        reasons.append("cancel_frame_mismatch")


def check_steps(case, records_list, starts, ends, reasons):
    """Argument lists against the template, confinement at exec and verified effects for every launch."""
    execs = {r.get("index"): r for r in records_list if r.get("kind") == "launch_exec"}
    for start in starts:
        index = start.get("index")
        worker, workload = start.get("worker_argv"), start.get("workload_argv")
        if start.get("launch_kind") == "shell":
            flags = SHELL_FLAGS.get(start.get("template"))
            if flags is None or not isinstance(worker, list) or not isinstance(workload, list) or \
                    worker[1:-1] != flags or workload != [WORKLOAD_BASH, *worker[1:]]:
                reasons.append(f"launch_template_argv:{index}")
        elif not isinstance(workload, list) or len(workload) != 2 or workload[1] != start.get("entry_path") or \
                not isinstance(worker, list) or worker[1:] != workload[1:]:
            reasons.append(f"launch_template_argv:{index}")
        facts = (execs.get(index) or {}).get("confinement")
        # The step enters the job network namespace by setns; the executor compares it with that namespace.
        if not isinstance(facts, dict) or any(facts.get(k) != v for k, v in CONFINEMENT.items()) or \
                not {*UNSHARED, "net"} <= set(facts.get("ns_differs") or ()) or facts.get("ns_unreadable") != [] or \
                facts.get("net_is_job") is not True or \
                not str(facts.get("cgroup") or "").endswith(f"/launch-{index}"):
            reasons.append(f"launch_confinement:{index}")
        end = ends.get(index)
        if end is not None and end.get("effects_withheld") is None:
            effects = end.get("effects")
            if not isinstance(effects, dict) or effects.get("workspace_complete") is not True or \
                    not HEX64.fullmatch(str(effects.get("workspace_sha256"))) or \
                    not isinstance(effects.get("workspace_sha256"), str) or \
                    not strict_int(effects.get("workspace_files")):
                reasons.append(f"launch_effects_unrecorded:{index}")
            copied = end.get("command_files_copied")
            if not isinstance(copied, dict) or any(
                    not isinstance(v, dict) or set(v) != {"size", "sha256"} or not strict_int(v["size"]) or
                    not isinstance(v["sha256"], str) or not HEX64.fullmatch(v["sha256"]) for v in copied.values()):
                reasons.append(f"launch_command_files:{index}")
        log = (end or {}).get("log")
        if end is not None and (not isinstance(log, dict) or not strict_int(log.get("job_dropped")) or
                                log.get("job_dropped") != 0):
            reasons.append(f"log_budget:{index}")
    if any(r.get("kind") == "log_overflow" for r in records_list):
        reasons.append("log_overflow")


def check_cache_absence(case, records_list, starts, reasons):
    """W06-W09 (F10): the cache payload path is absent from the workspace when the cache action first runs."""
    if case["id"] not in CACHE_CASES:
        return
    execs = {r.get("index"): r for r in records_list if r.get("kind") == "launch_exec"}
    first = next((i + 1 for i, want in enumerate(case["expected"]["launches"])
                  if str(want.get("action", "")).startswith("cache-")), None)
    want = {path: False for path in CACHE_PATHS}
    if first is None or (execs.get(first) or {}).get("paths_present") != want:
        reasons.append("cache_absence_unproved")


def check_checkout(case, records_list, reasons):
    """W02 (F9): the supervisor's plumbing facts after the checkout, after its post step and after the job."""
    if case["id"] not in CHECKOUT_CASES:
        return
    checks = [r for r in records_list if r.get("kind") == "checkout_check"]
    # Facts are owed for each checkout launch that completed; a missing launch is already its own reason.
    completed = {r.get("index") for r in records_list if r.get("kind") == "launch_end"}
    by_point = {(r.get("at"), r.get("index")): r for r in checks}
    if len(by_point) != len(checks):
        reasons.append("record_duplicate:checkout_check")
    first = by_point.get(("launch", CHECKOUT_AFTER[0]))
    if CHECKOUT_AFTER[0] not in completed:
        pass
    elif first is None or first.get("head") != GIT_AFTER_CHECKOUT["HEAD"] or \
            first.get("tree") != GIT_AFTER_CHECKOUT["tree"] or \
            any(first.get(k) is not True for k in ("status_clean", "repo_present", "config_read")) or \
            first.get("extraheader") is not False or first.get("credential") is not False or \
            not strict_int(first.get("untracked")) or first.get("untracked") != 0 or \
            first.get("index_matches") is not True:
        reasons.append("checkout_unclean:after_checkout")
    for point in (("launch", CHECKOUT_AFTER[1]), ("post_job", None)):
        if CHECKOUT_AFTER[1] not in completed:
            break
        got = by_point.get(point)
        if got is None or got.get("extraheader") is not False or got.get("credential") is not False or \
                got.get("token_absent") is not True or got.get("config_read") is not True:
            reasons.append(f"checkout_credentials:{point[0]}")


def check_cancel(case, records_list, budget, reasons):
    """W10: CancelRequest sent delay_seconds after the named launch's proved exec, before the deadline, then the
    signal to the step and its wait, in that order."""
    cancel = case.get("cancel")
    if not cancel:
        return
    sent = first_index(records_list, lambda r: r.get("kind") == "worker_cancel_sent")
    exe = first_index(records_list, lambda r: r.get("kind") == "launch_exec" and
                      r.get("index") == cancel["after_launch"] and r.get("exe_match") is True)
    signal_at = first_index(records_list, lambda r: r.get("kind") == "launch_cancel" and
                            r.get("index") == cancel["after_launch"])
    wait = first_index(records_list, lambda r: r.get("kind") == "launch_wait" and
                       r.get("index") == cancel["after_launch"])
    if None in (sent, exe, signal_at, wait) or not exe < sent < signal_at < wait:
        reasons.append("cancel_unproved")
        return
    facts = (single(records_list, "worker_wait", []) or {}).get("cancel")
    times = ("exec_proved_at", "sent_at", "waited", "deadline")
    if not isinstance(facts, dict) or facts.get("after_launch") != cancel["after_launch"] or \
            any(not strict_number(facts.get(k)) for k in times):
        reasons.append("cancel_timing")
        return
    # waited must be the difference of the two clock readings, not a value restated beside them.
    if facts["waited"] < cancel["delay_seconds"] or facts["waited"] > cancel["delay_seconds"] + 2 or \
            abs(facts["sent_at"] - facts["exec_proved_at"] - facts["waited"]) > 0.002 or \
            not facts["sent_at"] < facts["deadline"]:
        reasons.append("cancel_timing")


def check_fault(case, records_list, reasons):
    """W11: launch 1 ran once, its result was dropped once, and the client's replay of the same request after
    completion received it."""
    if not case.get("fault"):
        return
    starts = [i for i, r in enumerate(records_list) if r.get("kind") == "launch_start" and r.get("index") == 1]
    end = first_index(records_list, lambda r: r.get("kind") == "launch_end" and r.get("index") == 1)
    drops = [i for i, r in enumerate(records_list) if r.get("kind") == "fault_injected"]
    replays = [i for i, r in enumerate(records_list) if r.get("kind") == "launch_replay" and r.get("index") == 1]
    if len(starts) != 1 or end is None or len(drops) != 1 or records_list[drops[0]].get("index") != 1 or \
            not replays or not end < drops[0] < replays[0]:
        reasons.append("response_loss_unproved")


def check_transfers(case, decisions, records_list, reasons):
    """Successful operations in protocol order with matching finalized, stored and transferred bytes."""
    required = case["expected"].get("gateway", {}).get("required", [])
    for need in required:
        if need.startswith(("denied:", "legacy:")):
            continue
        matching = [d for d in decisions if decision_matches(d.get("decision", ""), need)]
        # An absent operation is already gateway_missing; this names one that was attempted and failed.
        if matching and not any(d.get("status") in SUCCESS_STATUS for d in matching):
            reasons.append(f"transfer_failed:{need}")
    if "blob:get" in required and not any(d.get("decision") == "blob:get" and d.get("method") == "GET" and
                                          d.get("status") == 200 for d in decisions):
        reasons.append("transfer_failed:blob:get_method")
    labels = [d.get("decision") for d in decisions]
    state = (single(records_list, "service_state", []) or {}).get("summary") or {}
    if any(r.get("kind") == "service_state" for r in records_list) and state.get("complete") is not True:
        reasons.append("service_state_incomplete")
    stored = {item.get("blob"): item for item in state.get("artifacts", []) + state.get("caches", [])
              if isinstance(item, dict) and item.get("finalized") and isinstance(item.get("blob"), str)}
    puts = [d for d in decisions if d.get("decision") == "blob:put"]
    # Only a successful GET carries downloaded bytes; a HEAD or a failed GET never counts as the download.
    gets = [d for d in decisions if d.get("decision") == "blob:get" and d.get("method") == "GET" and
            d.get("status") == 200]
    if "artifact:FinalizeArtifact" in required:
        order = [lab for lab in labels if lab in ("artifact:CreateArtifact", "blob:put", "artifact:FinalizeArtifact")]
        if not order or order[0] != "artifact:CreateArtifact" or order[-1] != "artifact:FinalizeArtifact" or \
                "blob:put" not in order[1:-1]:
            reasons.append("transfer_order:artifact_upload")
        final = next((d for d in decisions if d.get("decision") == "artifact:FinalizeArtifact"), {})
        if not artifact_upload_proved(puts, stored, final):
            reasons.append("transfer_bytes:artifact_upload")
    if "artifact:GetSignedArtifactURL" in required:
        lists = [d for d in decisions if d.get("decision") == "artifact:ListArtifacts"]
        if [d.get("fields") for d in lists[:2]] != [["name_filter"], ["id_filter"]]:
            reasons.append("transfer_order:artifact_list_filters")
        order = [lab for lab in labels if lab in ("artifact:ListArtifacts", "artifact:GetSignedArtifactURL", "blob:get")]
        if order[-2:] != ["artifact:GetSignedArtifactURL", "blob:get"] or order[:2] != ["artifact:ListArtifacts"] * 2:
            reasons.append("transfer_order:artifact_download")
        item = stored.get(gets[0].get("blob")) if len(gets) == 1 else None
        if item is None or not str(gets[0]["blob"]).startswith("artifact-") or not same_bytes(gets[0], item) or \
                item.get("hash") != f"sha256:{item.get('blob_sha256')}":
            reasons.append("transfer_bytes:artifact_download")
    cache = [d for d in decisions if str(d.get("decision", "")).startswith("cache:")]
    if cache:
        versions = {d.get("version") for d in cache} | \
            {c.get("version") for c in state.get("caches", []) if c.get("finalized")}
        if len(versions) != 1 or None in versions:
            reasons.append("cache_version_mismatch")
        lookup = next((d for d in cache if d.get("decision") == "cache:GetCacheEntryDownloadURL"), {})
        if lookup.get("hit") is not ("blob:get" in required):
            reasons.append("cache_lookup_result")
        final = next((d for d in cache if d.get("decision") == "cache:FinalizeCacheEntryUpload"), None)
        if final is not None:
            order = [lab for lab in labels if lab in ("cache:CreateCacheEntry", "blob:put",
                                                       "cache:FinalizeCacheEntryUpload")]
            if order[:1] != ["cache:CreateCacheEntry"] or order[-1:] != ["cache:FinalizeCacheEntryUpload"]:
                reasons.append("transfer_order:cache_upload")
            # actions/cache uploads its archive with one plain Put Blob (runner-cache-1, runner-cache-3).
            item = stored.get(puts[0].get("blob")) if len(puts) == 1 else None
            if item is None or puts[0].get("comp") is not None or puts[0].get("status") != 201 or \
                    not str(puts[0]["blob"]).startswith("cache-") or not same_bytes(puts[0], item) or \
                    str(final.get("size")) != str(item.get("blob_size")):
                reasons.append("transfer_bytes:cache_upload")
        if "blob:get" in required:
            # The restore reads an entry that existed before this job: a different blob from any new upload,
            # fetched before the new entry is created (W07, W08).
            item = stored.get(gets[0].get("blob")) if len(gets) == 1 else None
            create = first_index(decisions, lambda d: d.get("decision") == "cache:CreateCacheEntry")
            if item is None or not str(gets[0]["blob"]).startswith("cache-") or not same_bytes(gets[0], item) or \
                    any(p.get("blob") == gets[0]["blob"] for p in puts) or \
                    (create is not None and decisions.index(gets[0]) > create):
                reasons.append("transfer_bytes:cache_download")


def same_bytes(decision, item):
    """The transferred byte count and SHA-256 equal the stored blob's (strict types, hex digest)."""
    return strict_int(decision.get("bytes")) and decision["bytes"] == item.get("blob_size") and \
        isinstance(decision.get("sha256"), str) and HEX64.fullmatch(decision["sha256"]) is not None and \
        decision["sha256"] == item.get("blob_sha256")


def artifact_upload_proved(puts, stored, final):
    """@actions/artifact's upload: one Put Block, then one Put Block List, on one artifact blob.

    The stored blob is the concatenation of the listed blocks, and the
    gateway records only each body's digest, so with one block the block's
    bytes must be the stored blob; more blocks cannot be proved and fail. The
    block list body is XML naming the blocks, never artifact data.
    """
    if [p.get("comp") for p in puts] != ["block", "blocklist"] or \
            any(p.get("status") != 201 for p in puts) or puts[0].get("blob") != puts[1].get("blob"):
        return False
    item = stored.get(puts[0].get("blob"))
    return item is not None and str(puts[0]["blob"]).startswith("artifact-") and same_bytes(puts[0], item) and \
        final.get("hash") == item.get("hash") == f"sha256:{item.get('blob_sha256')}" and \
        str(final.get("size")) == str(item.get("blob_size"))


def check_export(case, records_list, host, reasons):
    """W04, W06, W07: exactly one complete export, reassembled and stored durably by the host before success."""
    chunks = [r for r in records_list if r.get("kind") == "service_export_chunk"]
    exports = [r for r in records_list if r.get("kind") == "service_export"]
    if not case.get("exports_service_state"):
        return
    if len(exports) != 1 or [c.get("index") for c in chunks] != list(range(len(chunks))) or \
            exports[0].get("chunks") != len(chunks) or any(not strict_int(c.get("size")) for c in chunks) or \
            sum(c["size"] for c in chunks) != exports[0].get("size"):
        reasons.append("service_export_incomplete")
        return
    stored = (host or {}).get("service_export") if isinstance(host, dict) else None
    if not isinstance(stored, dict) or stored.get("stored") is not True or \
            stored.get("sha256") != exports[0].get("sha256") or stored.get("size") != exports[0].get("size"):
        reasons.append("service_export_not_durable")


def io_ceiling_problems(limits):
    """Keys of IO_CEILING whose io.max value is missing, not a decimal integer, zero or above the ceiling.

    whost applies this before the permit; the validator applies it again to the saved record.
    """
    problems = []
    for key, ceiling in IO_CEILING.items():
        value = limits.get(key) if isinstance(limits, dict) else None
        if not isinstance(value, str) or not DECIMAL.fullmatch(value) or int(value) > ceiling:
            problems.append(key)
    return problems


GATE_CHECKS = ("vm_check", "qemu_binary", "qemu_devices", "host_cgroup", "host_parent_io", "vm_state_location",
               "qemu_paused")


def check_host_gate(case, host, reasons):
    """The emulator's limits read before the permit, the permit acknowledged, a normal exit, complete channels.

    Every gate is owed for W01 too: only host_cgroup may fail there, through the deliberate task-limit
    override, while the observed values, the slice, the disk ceilings and the empty serial files hold.
    """
    if not isinstance(host, dict):
        return
    checks = host.get("checks") if isinstance(host.get("checks"), dict) else {}
    cgroup = checks.get("host_cgroup") or {}
    if cgroup.get("values") != HOST_ACTUAL or \
            cgroup.get("in_t3build_slice") is not True:
        reasons.append("host_limits_unproved")
    for key in io_ceiling_problems((checks.get("host_parent_io") or {}).get("limits")):
        reasons.append(f"host_io_unproved:{key}")
    withheld = case.get("permit") == "withhold"
    for name in GATE_CHECKS:
        want = not (withheld and name == "host_cgroup")
        if not isinstance(checks.get(name), dict) or checks[name].get("pass") is not want:
            reasons.append(f"host_gate:{name}")
    if checks.get("serial_before_permit") != {"console": 0, "channel": 0}:
        reasons.append("host_gate:serial_before_permit")
    if withheld:
        return
    if host.get("permit") != "sent" or host.get("permit_ack") is not True:
        reasons.append("permit_unacknowledged")
    if host.get("launcher_exit") != 0 or not strict_int(host.get("launcher_exit")):
        reasons.append("launcher_exit_abnormal")
    complete = host.get("serial_complete")
    for channel in ("console", "channel"):
        if not isinstance(complete, dict) or complete.get(channel) is not True:
            reasons.append(f"serial_incomplete:{channel}")


def _gateway_reason(label):
    """legacy:cache_v1 becomes legacy_protocol:cache_v1; other forbidden labels are named as seen."""
    if label.startswith("legacy:"):
        return "legacy_protocol:" + label.split(":", 1)[1]
    return "gateway_forbidden:" + label


def _state_matches(expected, summary):
    def project(items, keys):
        return sorted((json.dumps({k: item.get(k) for k in keys}, sort_keys=True) for item in items))
    return project(expected.get("artifacts", []), ("name", "finalized", "zip_members")) == \
        project(summary.get("artifacts", []), ("name", "finalized", "zip_members")) and \
        project(expected.get("caches", []), ("key", "finalized", "members")) == \
        project(summary.get("caches", []), ("key", "finalized", "members"))


def load_json(path):
    with open(path) as handle:
        return json.load(handle)


class SavedRunError(ValueError):
    pass


def read_key_file(path):
    """The per-run key from the host's run.key.json: {"key": <64 hex characters>}."""
    doc = load_json(path)
    text = doc.get("key") if isinstance(doc, dict) else None
    if not isinstance(text, str) or not re.fullmatch(r"[0-9a-f]{64}", text):
        raise SavedRunError("run.key.json does not hold a 32-byte hex key")
    return bytes.fromhex(text)


def read_channel(run_dir, key, run_id):
    path = os.path.join(run_dir, "channel.bin")
    if not os.path.exists(path):
        return [], []
    with open(path, "rb") as handle:
        data = handle.read(records.MAX_CHANNEL_BYTES + 1)
    return records.verify(data, key, run_id) if data else ([], [])


def revalidate_run(run_dir, case_id, cases=None):
    """Recheck a saved run from its files alone: the hex key file, the channel, host record and reservation.

    W01 has no compile.json. The run is checked against the authorization
    its host record names, which must be the trial in force or a closed one,
    so the first trial's captures still replay after a later trial began.
    Returns the verdict document; raises OSError, ValueError or
    SavedRunError when an input is missing or malformed.
    """
    cases = cases or load_cases()
    if case_id not in cases["cases"]:
        raise SavedRunError(f"unknown case {case_id}")
    case = dict(cases["cases"][case_id], id=case_id)
    key = read_key_file(os.path.join(run_dir, "run.key.json"))
    record = load_json(os.path.join(run_dir, "host-record.json"))
    if not isinstance(record, dict) or not isinstance(record.get("run_id"), str):
        raise SavedRunError("host-record.json names no run")
    authorization = record.get("authorization")
    if authorization not in wtrial.known_authorizations():
        raise SavedRunError("host-record.json names no known trial authorization")
    compiled = None
    if case.get("permit") != "withhold":
        compiled = load_json(os.path.join(run_dir, "compile.json"))
    verified, problems = read_channel(run_dir, key, record["run_id"])
    return validate(case, verified, problems, record, compiled, record.get("reservation"), record["run_id"],
                    wbudget.effective(), authorization)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Recheck a saved Worker integration run.")
    parser.add_argument("case")
    parser.add_argument("run_dir")
    args = parser.parse_args(argv)
    try:
        result = revalidate_run(args.run_dir, args.case)
    except (OSError, ValueError) as error:
        print(json.dumps({"case": args.case, "error": f"{type(error).__name__}: {error}"[:300]}))
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0 if result["as_expected"] else 1


if __name__ == "__main__":
    sys.exit(main())
