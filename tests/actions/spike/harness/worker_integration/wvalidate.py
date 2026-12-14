"""Validate one Worker integration case from verified supervisor records and the host record.

Usage: python3 -IB wvalidate.py <case-id> <channel-file> <key-file> <run-id> <host-record> <compile-record>
                               <reservation>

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
import json
import os
import signal
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "confined"))
sys.path.insert(0, HERE)
import records  # noqa: E402
import wbudget  # noqa: E402
from gateway import decision_matches  # noqa: E402

REASON_KINDS = {"launch_refused": "launch_refused", "launch_conflict": "request_conflict",
                "launch_busy": "launch_busy", "launch_protocol_error": "protocol_error",
                "supervisor_error": "supervisor_error", "record_oversize": "record_oversize"}
LAUNCH_KINDS = ("launch_start", "launch_exec", "launch_wait", "launch_cleanup", "launch_end")
WORKER_EXIT_RESULT = {100: "success", 101: "success", 102: "failure", 103: "cancelled"}
CLAIM_RESULT = {"succeeded": "success", "succeededwithissues": "success", "failed": "failure",
                "canceled": "cancelled", "cancelled": "cancelled"}
HOST_TEARDOWN_KEYS = ("scope_absent", "process_absent", "domain_absent", "owned_removed")


def load_cases():
    with open(os.path.join(HERE, "frozen", "cases.json")) as handle:
        return json.load(handle)


def signal_name(number):
    try:
        return signal.Signals(number).name
    except (ValueError, TypeError):
        return None


def outcome_of(record):
    if record.get("outcome") == "exited" and isinstance(record.get("code"), int):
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
        if not isinstance(pid, int) or pid <= 1 or wait.get("pid") != pid or end.get("pid") != pid:
            reasons.append(f"launch_pid_mismatch:{index}")
        if outcome_of(wait) is None or outcome_of(wait) != outcome_of(end) or \
                wait.get("initiated") != end.get("initiated"):
            reasons.append(f"launch_wait_mismatch:{index}")
        sampled = clean.get("sampled_max")
        if clean.get("verified") is not True or not isinstance(clean.get("samples"), int) or \
                clean["samples"] < 1 or not isinstance(sampled, dict) or not sampled or \
                any(not isinstance(v, int) or isinstance(v, bool) for v in sampled.values()) or \
                clean.get("read_errors") != 0:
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
    if end.get("teardown_verified") is not True:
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
                mismatch[k].get("observed") in (None, v) for k, v in expect.items()):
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
    if workspace is None or workspace.get("complete") is not True:
        reasons.append("workspace_unobserved")
    else:
        check_files(expected.get("workspace_after", {}), workspace.get("files", {}), "workspace", reasons)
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
    reasons = sorted(set(reasons))
    result.update(verdict="pass" if not reasons else "rejected", reasons=reasons,
                  observed_launches=len(starts))
    result["as_expected"] = result["verdict"] == expected["verdict"] and reasons == sorted(expected["reasons"])
    return result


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("case")
    parser.add_argument("channel")
    parser.add_argument("key_file")
    parser.add_argument("run_id")
    parser.add_argument("host_record")
    parser.add_argument("compile_record")
    parser.add_argument("reservation")
    args = parser.parse_args()
    case = load_cases()["cases"][args.case]
    with open(args.channel, "rb") as handle:
        data = handle.read(records.MAX_CHANNEL_BYTES + 1)
    with open(args.key_file, "rb") as handle:
        key = handle.read()
    verified, problems = records.verify(data, key, args.run_id) if data else ([], [])
    result = validate(case, verified, problems, load_json(args.host_record), load_json(args.compile_record),
                      load_json(args.reservation), args.run_id)
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
