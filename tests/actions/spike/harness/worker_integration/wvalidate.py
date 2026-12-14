"""Validate one Worker integration case from verified supervisor records.

Usage: python3 -IB wvalidate.py <case-id> <channel-file> <key-file> <run-id> [--console-bytes N]

Only records whose HMAC verifies with the per-run key count (records.py,
read-only). The step output, the Worker's log, its job result and anything a
workflow prints are not evidence. The Worker's reported result is compared
as a claim: a mismatch is a reason, a match proves nothing on its own.

The verdict binds the frozen expectation to observations:

* launches: the supervisor's launch_start records in order, with the
  template, script digest or entry digest it computed from the files and the
  outcome its own wait returned (launch_end);
* refusals, conflicts, busy requests and protocol errors: each is a reason;
* command files: the digests the supervisor recorded when copying back;
* workspace: the supervisor's post-job hash of the workspace;
* gateway: the trusted gateway's decision labels;
* service state: the supervisor's export of the double state;
* teardown: the end record must report verified teardown.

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
from gateway import decision_matches  # noqa: E402

REASON_KINDS = {"launch_refused": "launch_refused", "launch_conflict": "request_conflict",
                "launch_busy": "launch_busy", "launch_protocol_error": "protocol_error",
                "supervisor_error": "supervisor_error", "record_oversize": "record_oversize"}


def load_cases():
    with open(os.path.join(HERE, "frozen", "cases.json")) as handle:
        return json.load(handle)


def signal_name(number):
    try:
        return signal.Signals(number).name
    except (ValueError, TypeError):
        return None


def outcome_matches(expected, end, cancels):
    """Compare one expected outcome with the supervisor's launch_end and cancel records."""
    if end is None:
        return False
    observed = {"exited": end.get("code")} if end.get("outcome") == "exited" else \
        {"signaled": signal_name(end.get("signal"))} if end.get("outcome") == "signaled" else None
    if observed is None:
        return False
    options = expected["any_of"] if "any_of" in expected else \
        [{k: v for k, v in expected.items() if k in ("exited", "signaled")}]
    if sum(1 for option in options if option == observed) != 1:
        return False
    want = expected.get("initiated")
    got = "cancel" if any(c.get("source") == "client" for c in cancels) else \
        "client_lost" if cancels else (end.get("initiated") or None)
    return want == got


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
        elif got.get("entry_sha256") != want["entry_sha256"]:
            reasons.append(f"launch_entry:{index}")
        if not outcome_matches(want["outcome"], ends.get(index), cancels.get(index, [])):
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


def validate(case, records_list, problems, console_bytes=None):
    """Return the verdict document for one case."""
    expected = case["expected"]
    result = {"case": case["id"], "expected_verdict": expected["verdict"],
              "expected_reasons": sorted(expected["reasons"])}
    if expected["verdict"] == "not_started" or case.get("permit") == "withhold":
        started = bool(records_list) or bool(console_bytes)
        result.update(verdict="started" if started else "not_started", reasons=[] if not started else ["started"])
        result["as_expected"] = result["verdict"] == expected["verdict"]
        return result
    reasons = [f"channel:{p}" for p in problems]
    starts = [r for r in records_list if r.get("kind") == "launch_start"]
    ends = {r.get("index"): r for r in records_list if r.get("kind") == "launch_end"}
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
    workspace = next((r for r in records_list if r.get("kind") == "workspace"), None)
    if workspace is None:
        reasons.append("workspace_unobserved")
    else:
        check_files(expected.get("workspace_after", {}), workspace.get("files", {}), "workspace", reasons)
    labels = [d.get("decision") for r in records_list if r.get("kind") == "gateway" for d in r.get("decisions", [])]
    for need in expected.get("gateway", {}).get("required", []):
        if not any(decision_matches(label, need) for label in labels):
            reasons.append(f"gateway_missing:{need}")
    for label in labels:
        # An unsupported protocol fails certification even when the case expects the attempt.
        if label.startswith("legacy:") or \
                any(decision_matches(label, bad) for bad in expected.get("gateway", {}).get("forbidden", [])):
            reasons.append(_gateway_reason(label))
    if "service_state_after" in expected:
        state = next((r for r in records_list if r.get("kind") == "service_state"), None)
        if state is None or not _state_matches(expected["service_state_after"], state.get("summary", {})):
            reasons.append("service_state")
    claim = next((r for r in records_list if r.get("kind") == "worker_result"), None)
    if claim is None or claim.get("result") != expected["job_result"]:
        reasons.append("job_result_mismatch")
    end = records_list[-1] if records_list and records_list[-1].get("kind") == "end" else {}
    if end.get("teardown_verified") is not True:
        reasons.append("teardown_unverified")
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("case")
    parser.add_argument("channel")
    parser.add_argument("key_file")
    parser.add_argument("run_id")
    parser.add_argument("--console-bytes", type=int, default=None)
    args = parser.parse_args()
    case = load_cases()["cases"][args.case]
    with open(args.channel, "rb") as handle:
        data = handle.read(records.MAX_CHANNEL_BYTES + 1)
    key = open(args.key_file, "rb").read()
    if data:
        verified, problems = records.verify(data, key, args.run_id)
    else:
        verified, problems = [], []
    print(json.dumps(validate(case, verified, problems, args.console_bytes), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
