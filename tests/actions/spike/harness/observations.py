"""Reference controller verdicts for M0 observation sequences.

judge(case) applies the derivation rules frozen in
negative/observations.json (revision 2) and the refinements in
negative/observations-r3.json (revision 3) to one case's preconditions and
sequence, and returns per-frame verdicts plus the derived terminal state.
Two round-one judge corrections apply on top: a step's first accepted
exit or signal is final, so another outcome for it under a new seq is the
repeated_outcome breach; and launch, exit, skip, cancellation and teardown
state belongs to one claim, so a claim fenced in after a verified teardown
starts fresh, while steps a fenced claim ran without a verified teardown
stay executed for its successors.
judge_dispatch(case) applies negative/dispatch-ids.json. It is a
declarative oracle check for simulated control-channel input, not an
engine or a controller implementation.
"""

BREACHES = {"launch_without_permit", "conflicting_duplicate", "second_execution", "repeated_outcome"}


def _key(step):
    return (step["ordinal"], step["phase"]) if step else None


def _content(frame):
    return {k: v for k, v in frame.items() if k != "seq"}


class _Claim:
    """Lifecycle state of one claim generation.

    A claim never reads another claim's launches, exits, skips,
    cancellation or teardown. The one exception is ``executed``: steps a
    fenced claim launched without a verified teardown. Their guest was
    never proven gone, so a later claim may not launch them again.
    """

    def __init__(self, executed=frozenset()):
        self.permits = {}
        self.launches = {}
        self.exits = {}
        self.skips = set()
        self.cancelled = False
        self.teardown = False
        self.executed = frozenset(executed)

    def pending_executions(self):
        own = frozenset() if self.teardown else frozenset(self.launches)
        return self.executed | own


def judge(case):
    """Judge one observation sequence.

    Frames are judged in the scope of their claim. The active claim is the
    highest claim with an accepted permit_issued; frames of a lower claim
    are superseded_claim, and non-permit frames of a higher, unissued claim
    change no state. Breaches are kept for the whole attempt, so a breach
    under a fenced claim still blocks success under the next one.
    """
    plan = case["preconditions"]["authorized_plan"]
    seen = {}
    frames = []
    claims = {}
    active_claim = None
    breaches = set()

    def scope(number):
        if number not in claims:
            claims[number] = _Claim()
        return claims[number]

    for frame in case["sequence"]:
        if frame["source"] != "observer":
            frames.append(["reject", "guest_source_not_evidence"])
            continue
        number = frame["claim"]
        if active_claim is not None and number < active_claim:
            frames.append(["reject", "superseded_claim"])
            continue
        fencing = frame["kind"] == "permit_issued" and active_claim is not None and number > active_claim
        if active_claim is not None and number > active_claim and not fencing:
            # A launch for an unissued claim is still an unauthorized
            # execution; any other frame for it is simply not evidence.
            verdict = (["reject", "launch_without_permit"] if frame["kind"] == "launch"
                       else ["reject", "unissued_claim"])
        elif claims.get(number) is not None and claims[number].teardown:
            verdict = ["reject", "after_teardown"]
        else:
            if fencing:
                scope(number).executed |= claims[active_claim].pending_executions()
            claim = scope(number)
            verdict = _judge_frame(frame, seen, claim)
            if verdict[0] == "accept":
                kind = frame["kind"]
                if kind == "permit_issued":
                    if active_claim is None or number > active_claim:
                        active_claim = number
                    claim.permits[frame["permit"]] = "issued"
                elif kind == "permit_revoked":
                    claim.permits[frame["permit"]] = "revoked"
                    claim.cancelled = True
                elif kind == "cancel_requested":
                    claim.cancelled = True
                elif kind == "teardown_verified":
                    claim.teardown = True
        if verdict[0] == "reject" and verdict[1] in BREACHES:
            breaches.add(verdict[1])
        frames.append(verdict)

    if active_claim is not None:
        final = claims[active_claim]
    elif claims:
        final = claims[max(claims)]
    else:
        final = _Claim()

    missing = []
    for step in plan:
        key = (step["ordinal"], step["phase"])
        if step.get("skip"):
            if key not in final.skips:
                missing.append({"ordinal": key[0], "phase": key[1]})
        elif key not in final.launches or key not in final.exits:
            missing.append({"ordinal": key[0], "phase": key[1]})

    if not final.teardown:
        state, reason = "none", None
    elif final.cancelled:
        state, reason = "cancelled", None
    elif breaches:
        state, reason = "recovery_required", None
    elif missing:
        state, reason = "failure", "missing_required_step"
    else:
        tolerated = {(s["ordinal"], s["phase"]) for s in plan if s.get("continue_on_error")}
        failed = any(code != 0 and key not in tolerated for key, code in final.exits.items())
        state, reason = ("failure", None) if failed else ("success", None)

    records = [
        {"step": {"ordinal": k[0], "phase": k[1]}, "launch": True, "exit_code": final.exits[k]}
        for k in sorted(final.launches)
        if k in final.exits
    ]
    return {"frames": frames, "missing": missing, "terminal_job_state": state,
            "terminal_reason": reason, "accepted_step_records": records, "reusable": final.teardown}


def _judge_frame(frame, seen, claim):
    # Sequence numbers restart per claim generation (revision 3, F3).
    seq = (frame["claim"], frame["seq"])
    if seq in seen:
        if seen[seq] == _content(frame):
            return ["ignore_duplicate", "same_seq_same_content"]
        return ["reject", "conflicting_duplicate"]
    kind = frame["kind"]
    key = _key(frame.get("step"))
    if kind == "launch":
        state = claim.permits.get(frame["permit"])
        if frame["permit"] is None or state is None:
            return ["reject", "launch_without_permit"]
        if state == "revoked":
            return ["reject", "permit_revoked"]
        if key in claim.launches or key in claim.executed:
            return ["reject", "second_execution"]
        claim.launches[key] = frame["seq"]
    elif kind in ("exit", "signal"):
        if key not in claim.launches:
            return ["reject", "exit_without_launch"]
        # The first accepted process outcome is final. Another outcome for
        # the same step under a new seq is not a retry (retries reuse the
        # seq) but a second, possibly contradicting report.
        if key in claim.exits:
            return ["reject", "repeated_outcome"]
        claim.exits[key] = frame["exit_code"] if kind == "exit" else "signal"
    elif kind == "skip":
        claim.skips.add(key)
    seen[seq] = _content(frame)
    return ["accept", None]


def judge_dispatch(case):
    """Return one verdict per delivery: new, duplicate or conflicting.

    Identity is (kind, id), carried outside the payload. Equal payloads
    under different IDs are distinct occurrences; a replayed ID with the
    same payload is a duplicate; a replayed ID with another payload is
    rejected and the first delivery is kept.
    """
    seen = {}
    verdicts = []
    for delivery in case["deliveries"]:
        key = (delivery["kind"], delivery["id"])
        if key not in seen:
            seen[key] = delivery["payload"]
            verdicts.append("new")
        elif seen[key] == delivery["payload"]:
            verdicts.append("duplicate")
        else:
            verdicts.append("conflicting")
    return {"verdicts": verdicts, "occurrences": len(seen)}
