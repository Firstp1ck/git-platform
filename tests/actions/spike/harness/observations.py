"""Reference controller verdicts for M0 observation sequences.

judge(case) applies the derivation rules frozen in
negative/observations.json to one case's preconditions and sequence and
returns per-frame verdicts plus the derived terminal state. It is a
declarative oracle check for simulated control-channel input, not an
engine or a controller implementation.
"""

BREACHES = {"launch_without_permit", "conflicting_duplicate", "second_execution"}


def _key(step):
    return (step["ordinal"], step["phase"]) if step else None


def _content(frame):
    return {k: v for k, v in frame.items() if k != "seq"}


def judge(case):
    plan = case["preconditions"]["authorized_plan"]
    seen = {}
    frames = []
    active_claim = None
    permits = {}
    launches = {}
    exits = {}
    skips = set()
    cancelled = teardown = False
    breaches = set()

    for frame in case["sequence"]:
        if frame["source"] == "observer" and active_claim is not None and frame["claim"] < active_claim:
            frames.append(["reject", "superseded_claim"])
            continue
        verdict = _judge_frame(frame, seen, permits, launches, exits, skips)
        if verdict[0] == "accept" and frame["source"] == "observer":
            kind = frame["kind"]
            if kind == "permit_issued":
                if active_claim is None or frame["claim"] > active_claim:
                    active_claim = frame["claim"]
                permits[(frame["claim"], frame["permit"])] = "issued"
            elif kind == "permit_revoked":
                permits[(frame["claim"], frame["permit"])] = "revoked"
                cancelled = True
            elif kind == "cancel_requested":
                cancelled = True
            elif kind == "teardown_verified":
                teardown = True
        if verdict[0] == "reject" and verdict[1] in BREACHES:
            breaches.add(verdict[1])
        frames.append(verdict)

    missing = []
    for step in plan:
        key = (step["ordinal"], step["phase"])
        if step.get("skip"):
            if key not in skips:
                missing.append({"ordinal": key[0], "phase": key[1]})
        elif key not in launches or key not in exits:
            missing.append({"ordinal": key[0], "phase": key[1]})

    if not teardown:
        state, reason = "none", None
    elif cancelled:
        state, reason = "cancelled", None
    elif breaches:
        state, reason = "recovery_required", None
    elif missing:
        state, reason = "failure", "missing_required_step"
    else:
        tolerated = {(s["ordinal"], s["phase"]) for s in plan if s.get("continue_on_error")}
        failed = any(code != 0 and key not in tolerated for key, code in exits.items())
        state, reason = ("failure", None) if failed else ("success", None)

    records = [
        {"step": {"ordinal": k[0], "phase": k[1]}, "launch": True, "exit_code": exits[k]}
        for k in sorted(launches)
        if k in exits
    ]
    return {"frames": frames, "missing": missing, "terminal_job_state": state,
            "terminal_reason": reason, "accepted_step_records": records}


def _judge_frame(frame, seen, permits, launches, exits, skips):
    if frame["source"] != "observer":
        return ["reject", "guest_source_not_evidence"]
    seq = frame["seq"]
    if seq in seen:
        if seen[seq] == _content(frame):
            return ["ignore_duplicate", "same_seq_same_content"]
        return ["reject", "conflicting_duplicate"]
    kind = frame["kind"]
    key = _key(frame.get("step"))
    if kind == "launch":
        state = permits.get((frame["claim"], frame["permit"]))
        if frame["permit"] is None or state is None:
            return ["reject", "launch_without_permit"]
        if state == "revoked":
            return ["reject", "permit_revoked"]
        if key in launches:
            return ["reject", "second_execution"]
        launches[key] = frame["seq"]
    elif kind == "exit":
        if key not in launches:
            return ["reject", "exit_without_launch"]
        exits[key] = frame["exit_code"]
    elif kind == "signal":
        if key not in launches:
            return ["reject", "exit_without_launch"]
        exits[key] = "signal"
    elif kind == "skip":
        skips.add(key)
    seen[seq] = _content(frame)
    return ["accept", None]
