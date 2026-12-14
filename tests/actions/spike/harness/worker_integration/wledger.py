"""Durable exclusive ledger for the twelve Worker integration starts.

A fresh ledger, separate from every earlier trial record: the directory is
named in frozen/budget.json and must contain nothing but the parent's
approval.json when it is initialised. Every entry is its own file, created
with O_EXCL and fsynced together with the directory, so a reservation can
never be rewritten, repeated or forgotten after a crash.

Rules (frozen/budget.json "starts"):

* cases run in the fixed order; reserve() refuses anything but the next one;
* at most twelve reservations, and every reservation counts, including a
  withheld permit, a failed start and an interruption; there are no retries;
* a dependent case whose source case did not pass is skipped before
  reservation and consumes nothing;
* a reservation without an outcome, an outcome that asks to stop, or an
  unreadable entry stops the sequence; nothing further can be reserved.

All writers hold an exclusive flock on the ledger's lock file, so two
launchers cannot interleave.
"""

import fcntl
import json
import os
import re
import time

ENTRY = re.compile(r"(\d{2})-(W\d{2})-(reserve|outcome|skip)\.json")
ALLOWED_AT_INIT = {"approval.json"}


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


class Ledger:
    def __init__(self, directory, cases):
        self.directory = directory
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

    # ---- setup ---------------------------------------------------------
    def init(self, revision):
        """Create the header once. Refuses a directory holding anything but approval.json."""
        present = set(os.listdir(self.directory)) - {"lock"}
        if present - ALLOWED_AT_INIT:
            raise LedgerRefused("ledger_not_fresh", ",".join(sorted(present - ALLOWED_AT_INIT))[:200])
        _write_exclusive(self.directory, "ledger.json", {
            "authorization": self.authorization, "order": self.order, "cap": self.cap, "retries": 0,
            "revision": revision, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    # ---- state ---------------------------------------------------------
    def state(self):
        """Parse every entry; raise LedgerRefused on anything unexpected."""
        try:
            with open(os.path.join(self.directory, "ledger.json")) as handle:
                header = json.load(handle)
        except (OSError, ValueError) as error:
            raise LedgerRefused("ledger_unreadable", str(error)[:200]) from None
        if header.get("authorization") != self.authorization or header.get("order") != self.order or \
                header.get("cap") != self.cap:
            raise LedgerRefused("ledger_header_mismatch")
        reserved, outcomes, skipped = {}, {}, {}
        for name in sorted(os.listdir(self.directory)):
            if name in ("ledger.json", "lock", "approval.json"):
                continue
            match = ENTRY.fullmatch(name)
            if not match:
                raise LedgerRefused("ledger_unexpected_file", name[:100])
            seq, case, kind = int(match.group(1)), match.group(2), match.group(3)
            try:
                with open(os.path.join(self.directory, name)) as handle:
                    entry = json.load(handle)
            except (OSError, ValueError):
                raise LedgerRefused("ledger_unreadable", name) from None
            if entry.get("case") != case or entry.get("seq") != seq:
                raise LedgerRefused("ledger_entry_mismatch", name)
            {"reserve": reserved, "outcome": outcomes, "skip": skipped}[kind][case] = entry
        return header, reserved, outcomes, skipped

    def next_case(self):
        """The next case to reserve or skip, or None when the sequence is complete or stopped."""
        _, reserved, outcomes, skipped = self.state()
        for case in reserved:
            if case not in outcomes:
                raise LedgerRefused("outcome_missing", case)
            if outcomes[case].get("stop"):
                raise LedgerRefused("sequence_stopped", case)
        for case in self.order:
            if case not in reserved and case not in skipped:
                return case
        return None

    def _seq(self):
        _, reserved, outcomes, skipped = self.state()
        return len(reserved) + len(skipped)

    def reserve(self, case, revision):
        """Reserve the next start, or record a dependency skip. Returns "reserved" or "skipped"."""
        if self.lock_fd is None:
            raise LedgerRefused("ledger_not_locked")
        want = self.next_case()
        if want is None:
            raise LedgerRefused("sequence_complete")
        if case != want:
            raise LedgerRefused("out_of_order", f"next is {want}, asked {case}")
        _, reserved, outcomes, _ = self.state()
        seq = self._seq()
        source = self.dependencies.get(case)
        if source is not None:
            verdict = outcomes.get(source, {}).get("verdict")
            if verdict != "pass":
                _write_exclusive(self.directory, f"{seq:02d}-{case}-skip.json",
                                 {"case": case, "seq": seq, "source": source, "source_verdict": verdict})
                return "skipped"
        if len(reserved) >= self.cap:
            raise LedgerRefused("start_cap_reached", str(self.cap))
        _write_exclusive(self.directory, f"{seq:02d}-{case}-reserve.json",
                         {"case": case, "seq": seq, "start": len(reserved) + 1, "revision": revision,
                          "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        return "reserved"

    def record_outcome(self, case, verdict, stop, detail):
        """Record the outcome of a reserved start. stop=True ends the sequence."""
        if self.lock_fd is None:
            raise LedgerRefused("ledger_not_locked")
        _, reserved, outcomes, _ = self.state()
        if case not in reserved:
            raise LedgerRefused("not_reserved", case)
        if case in outcomes:
            raise LedgerRefused("outcome_exists", case)
        seq = reserved[case]["seq"]
        _write_exclusive(self.directory, f"{seq:02d}-{case}-outcome.json",
                         {"case": case, "seq": seq, "verdict": verdict, "stop": bool(stop), "detail": detail})
