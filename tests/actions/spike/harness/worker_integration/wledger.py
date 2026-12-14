"""Durable exclusive ledger for the twelve Worker integration starts.

A fresh ledger, separate from every earlier trial record: the directory is
named by the trial in force (wtrial.py) and must contain nothing but the
parent's approval.json when it is initialised. Every entry is its own file, created
with O_EXCL and fsynced together with the directory, so a reservation can
never be rewritten, repeated or forgotten after a crash.

Rules (frozen/budget.json "starts"):

* cases run in the fixed order; reserve() refuses anything but the next one;
* at most twelve reservations, and every reservation counts, including a
  withheld permit, a failed start and an interruption; there are no retries;
* a dependent case whose source case did not pass is skipped before
  reservation and consumes nothing;
* a reservation without an outcome, an outcome that asks to stop, an outcome
  without affirmative host cleanup and verified teardown, or an unreadable
  entry stops the sequence; nothing further can be reserved.

state() parses the whole directory and refuses anything that is not the
exact prefix the rules allow: sequence numbers 0..n-1 without gaps, in the
frozen order, one reserve or skip per case, an outcome only directly after
its own reservation, a skip only when the source's recorded verdict was not
pass, and every reservation naming the header's revision and authorization.

The live ledger directory (wtrial.active()) is reachable only with
synthetic=False; synthetic ledgers, used by tests, refuse that directory.
The directory of a closed earlier trial is refused in both modes.
All writers hold an exclusive flock on the ledger's lock file, so two
launchers cannot interleave.
"""

import fcntl
import hashlib
import json
import os
import re
import time

ENTRY = re.compile(r"(\d{2})-(W\d{2})-(reserve|outcome|skip)\.json")
ALLOWED_AT_INIT = {"approval.json"}
# Per-start evidence (host record, channel, verdict) lives beside the entries, never inside an entry.
RUNS = "runs"
RUN_ID = re.compile(r"[0-9a-f]{32}")
HEADER_KEYS = {"authorization", "order", "cap", "retries", "revision", "created"}


def synthetic_run_id(case):
    """The run ID a synthetic ledger assigns when a test reserves without one; never accepted live."""
    return hashlib.sha256(f"synthetic-run:{case}".encode()).hexdigest()[:32]


def valid_run_id(value):
    return isinstance(value, str) and RUN_ID.fullmatch(value) is not None


def run_dir_name(seq, case, run_id):
    return f"{seq:02d}-{case}-{run_id}"


class LedgerRefused(Exception):
    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _write_exclusive(directory, name, obj):
    path = os.path.join(directory, name)
    data = (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise ValueError("entry too large")
    return json.loads(data)


class Ledger:
    def __init__(self, directory, cases, live_dir, synthetic, closed_dirs=()):
        """live_dir: the ledger directory of the trial in force. synthetic=True refuses it; False requires it.

        closed_dirs: ledger directories of earlier trials. They are refused
        in both modes, so neither a start nor a test can open a closed ledger.
        """
        real = os.path.realpath(directory)
        if real in {os.path.realpath(closed) for closed in closed_dirs}:
            raise LedgerRefused("ledger_closed", directory[:200])
        if synthetic and real == os.path.realpath(live_dir):
            raise LedgerRefused("live_ledger_in_synthetic_mode")
        if not synthetic and directory != live_dir:
            raise LedgerRefused("ledger_override_refused", directory[:200])
        self.directory = directory
        self.synthetic = synthetic
        self.order = list(cases["order"])
        self.cap = cases["start_cap"]
        self.dependencies = dict(cases["dependencies"])
        self.authorization = cases["authorization"]
        self.lock_fd = None

    # ---- locking -------------------------------------------------------
    def __enter__(self):
        self.lock_fd = os.open(os.path.join(self.directory, "lock"),
                               os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            self.lock_fd = None
            raise LedgerRefused("ledger_locked") from None
        return self

    def __exit__(self, *exc):
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def _locked(self):
        if self.lock_fd is None:
            raise LedgerRefused("ledger_not_locked")

    # ---- setup ---------------------------------------------------------
    def init(self, revision):
        """Create the header once. Refuses a directory holding anything but approval.json."""
        self._locked()
        present = set(os.listdir(self.directory)) - {"lock"}
        if present - ALLOWED_AT_INIT:
            raise LedgerRefused("ledger_not_fresh", ",".join(sorted(present - ALLOWED_AT_INIT))[:200])
        pattern = r"[0-9a-f]{40}|rev[0-9A-Za-z-]*" if self.synthetic else r"[0-9a-f]{40}"
        if not isinstance(revision, str) or not re.fullmatch(pattern, revision):
            raise LedgerRefused("revision_invalid")
        _write_exclusive(self.directory, "ledger.json", {
            "authorization": self.authorization, "order": self.order, "cap": self.cap, "retries": 0,
            "revision": revision, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    # ---- state ---------------------------------------------------------
    def state(self):
        """Parse and check every entry; raise LedgerRefused on anything but an allowed exact prefix.

        Returns (header, reserved, outcomes, skipped), each a dict keyed by case.
        """
        try:
            header = _read_json(os.path.join(self.directory, "ledger.json"))
        except (OSError, ValueError) as error:
            raise LedgerRefused("ledger_unreadable", str(error)[:200]) from None
        if not isinstance(header, dict) or set(header) != HEADER_KEYS or \
                header["authorization"] != self.authorization or header["order"] != self.order or \
                header["cap"] != self.cap or header["retries"] != 0:
            raise LedgerRefused("ledger_header_mismatch")
        entries = []
        for name in os.listdir(self.directory):
            if name in ("ledger.json", "lock", "approval.json"):
                continue
            if name == RUNS:
                if os.path.islink(os.path.join(self.directory, name)) or \
                        not os.path.isdir(os.path.join(self.directory, name)):
                    raise LedgerRefused("ledger_unexpected_file", name)
                continue
            match = ENTRY.fullmatch(name)
            if not match:
                raise LedgerRefused("ledger_unexpected_file", name[:100])
            seq, case, kind = int(match.group(1)), match.group(2), match.group(3)
            try:
                entry = _read_json(os.path.join(self.directory, name))
            except (OSError, ValueError):
                raise LedgerRefused("ledger_unreadable", name) from None
            if not isinstance(entry, dict) or entry.get("case") != case or entry.get("seq") != seq:
                raise LedgerRefused("ledger_entry_mismatch", name)
            entries.append((seq, 0 if kind != "outcome" else 1, case, kind, entry))
        entries.sort(key=lambda e: (e[0], e[1]))
        reserved, outcomes, skipped = {}, {}, {}
        position = 0
        for seq, _, case, kind, entry in entries:
            if kind == "outcome":
                if case not in reserved or reserved[case]["seq"] != seq or case in outcomes:
                    raise LedgerRefused("ledger_outcome_out_of_place", case)
                if not isinstance(entry.get("host_cleanup"), bool) or \
                        not isinstance(entry.get("teardown_verified"), bool) or \
                        not isinstance(entry.get("stop"), bool) or not isinstance(entry.get("verdict"), str):
                    raise LedgerRefused("ledger_outcome_malformed", case)
                # An outcome binds the authorization, revision and reservation it closes; one copied from
                # another ledger, revision or start does not count.
                run_id = entry.get("run_id")
                run_dir = (entry.get("detail") or {}).get("run_dir") if isinstance(entry.get("detail"), dict) \
                    else None
                if entry.get("revision") != header["revision"] or entry.get("authorization") != self.authorization \
                        or entry.get("start") != reserved[case].get("start") or \
                        entry.get("reserved_at") != reserved[case].get("at") or \
                        not valid_run_id(run_id) or run_id != reserved[case].get("run_id") or \
                        (run_dir is not None and run_dir != run_dir_name(seq, case, run_id)):
                    raise LedgerRefused("ledger_outcome_unbound", case)
                outcomes[case] = entry
                continue
            if seq != position or position >= len(self.order) or self.order[position] != case:
                raise LedgerRefused("ledger_sequence_gap", f"{seq:02d}-{case}")
            if case in reserved or case in skipped:
                raise LedgerRefused("ledger_duplicate", case)
            prior = self.order[:position]
            for earlier in prior:
                if earlier in reserved and self._blocking(earlier, outcomes):
                    raise LedgerRefused("ledger_entry_after_stop", case)
            if kind == "reserve":
                if entry.get("revision") != header["revision"] or entry.get("authorization") != self.authorization \
                        or not valid_run_id(entry.get("run_id")):
                    raise LedgerRefused("ledger_reservation_mismatch", case)
                if entry.get("start") != len(reserved) + 1 or len(reserved) >= self.cap:
                    raise LedgerRefused("ledger_start_count", case)
                reserved[case] = entry
            else:
                source = self.dependencies.get(case)
                if source is None or entry.get("source") != source:
                    raise LedgerRefused("ledger_skip_invalid", case)
                source_verdict = outcomes.get(source, {}).get("verdict") if source in reserved else None
                if source in reserved and source not in outcomes:
                    raise LedgerRefused("ledger_skip_invalid", case)
                if source_verdict == "pass" or entry.get("source_verdict") != source_verdict:
                    raise LedgerRefused("ledger_skip_contradicts_source", case)
                skipped[case] = entry
            position += 1
        return header, reserved, outcomes, skipped

    @staticmethod
    def _blocking(case, outcomes):
        """A reservation stops the sequence unless its outcome affirms cleanup and does not ask to stop."""
        outcome = outcomes.get(case)
        return outcome is None or outcome["stop"] or not outcome["host_cleanup"] or not outcome["teardown_verified"]

    def next_case(self):
        """The next case to reserve or skip, or None when the sequence is complete."""
        _, reserved, outcomes, skipped = self.state()
        for case in reserved:
            if case not in outcomes:
                raise LedgerRefused("outcome_missing", case)
            if self._blocking(case, outcomes):
                raise LedgerRefused("sequence_stopped", case)
        for case in self.order:
            if case not in reserved and case not in skipped:
                return case
        return None

    def reserve(self, case, revision, authorization, run_id=None):
        """Reserve the next start for run_id, or record a dependency skip. Returns "reserved" or "skipped".

        The reservation binds run_id: the evidence directory and the outcome
        must name the same one. The live ledger requires it; a synthetic
        ledger assigns synthetic_run_id(case) when a test leaves it out.
        """
        self._locked()
        if run_id is None and self.synthetic:
            run_id = synthetic_run_id(case)
        if not valid_run_id(run_id):
            raise LedgerRefused("run_id_invalid")
        header, reserved, outcomes, skipped = self.state()
        if revision != header["revision"]:
            raise LedgerRefused("revision_mismatch")
        if authorization != self.authorization:
            raise LedgerRefused("authorization_mismatch")
        want = self.next_case()
        if want is None:
            raise LedgerRefused("sequence_complete")
        if case != want:
            raise LedgerRefused("out_of_order", f"next is {want}, asked {case}")
        seq = len(reserved) + len(skipped)
        source = self.dependencies.get(case)
        if source is not None:
            verdict = outcomes.get(source, {}).get("verdict") if source in reserved else None
            if verdict != "pass":
                _write_exclusive(self.directory, f"{seq:02d}-{case}-skip.json",
                                 {"case": case, "seq": seq, "source": source, "source_verdict": verdict})
                return "skipped"
        if len(reserved) >= self.cap:
            raise LedgerRefused("start_cap_reached", str(self.cap))
        _write_exclusive(self.directory, f"{seq:02d}-{case}-reserve.json",
                         {"case": case, "seq": seq, "start": len(reserved) + 1, "revision": revision,
                          "authorization": authorization, "run_id": run_id,
                          "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        return "reserved"

    def run_dir(self, case, run_id):
        """Create the evidence directory of a reserved start: runs/<seq>-<case>-<run_id>."""
        self._locked()
        _, reserved, _, _ = self.state()
        if case not in reserved:
            raise LedgerRefused("not_reserved", case)
        if run_id != reserved[case]["run_id"]:
            raise LedgerRefused("run_id_mismatch", case)
        runs = os.path.join(self.directory, RUNS)
        os.makedirs(runs, mode=0o700, exist_ok=True)
        path = os.path.join(runs, run_dir_name(reserved[case]["seq"], case, run_id))
        os.mkdir(path, 0o700)
        return path

    def reservation(self, case):
        self._locked()
        return self.state()[1].get(case)

    def outcome(self, case):
        self._locked()
        return self.state()[2].get(case)

    def record_outcome(self, case, verdict, stop, detail, *, host_cleanup, teardown_verified, run_id=None):
        """Record the outcome of a reserved start.

        stop=True, host_cleanup=False or teardown_verified=False each end the
        sequence; the stop flag is stored as given and the gate is applied by
        next_case(), so a contradictory record can never let the next case run.
        run_id must be the reservation's (a synthetic ledger defaults it to
        synthetic_run_id(case)), and a run_dir in detail must be its directory.
        """
        self._locked()
        _, reserved, outcomes, _ = self.state()
        if case not in reserved:
            raise LedgerRefused("not_reserved", case)
        if case in outcomes:
            raise LedgerRefused("outcome_exists", case)
        for flag in (stop, host_cleanup, teardown_verified):
            if not isinstance(flag, bool):
                raise LedgerRefused("outcome_flag_not_bool")
        if run_id is None and self.synthetic:
            run_id = synthetic_run_id(case)
        if not valid_run_id(run_id):
            raise LedgerRefused("outcome_run_id_invalid")
        seq = reserved[case]["seq"]
        if run_id != reserved[case]["run_id"]:
            raise LedgerRefused("run_id_mismatch", case)
        run_dir = detail.get("run_dir") if isinstance(detail, dict) else None
        if run_dir is not None and run_dir != run_dir_name(seq, case, run_id):
            raise LedgerRefused("run_dir_mismatch", case)
        header = self.state()[0]
        _write_exclusive(self.directory, f"{seq:02d}-{case}-outcome.json",
                         {"case": case, "seq": seq, "verdict": verdict, "stop": stop, "host_cleanup": host_cleanup,
                          "teardown_verified": teardown_verified, "detail": detail,
                          "revision": header["revision"], "authorization": self.authorization,
                          "start": reserved[case]["start"], "reserved_at": reserved[case].get("at"),
                          "run_id": run_id})
