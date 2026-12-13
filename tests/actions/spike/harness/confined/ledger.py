"""Durable start ledger for the one authorized clean confined trial.

The ledger lives in one fixed private directory (LEDGER_DIR, also named in
clean-20261214/spec.json). host.py has no option to change it; tests pass a
temporary directory to these functions directly.

Entries, each created exclusively (O_EXCL) and fsynced with its directory:

  authorization.json   written with the first reservation; names the spec
  NN-CASE.reserved     written before QEMU is invoked for start NN
  NN-CASE.outcome      written once after teardown; never overwritten
  NN-CASE/             private run records of start NN (mode 0700)
  .lock                flock held by the one host process that owns a start

A start is refused when the cap is reached, the case is consumed or out of
order, any entry is unknown, malformed or conflicting, or an earlier start has
no outcome, an unverified teardown, a host error or a failed validation.
Nothing is ever released or retried.
"""

import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat

LEDGER_DIR = Path("/mnt/SSD_NVME_4TB/Development/Reviews/git-platform-confined-20261214-clean")
AUTH_FILE = "authorization.json"
LOCK_FILE = ".lock"
ENTRY = re.compile(r"([0-9]{2})-(K[1-5])(\.reserved|\.outcome|)")


class LedgerRefusal(RuntimeError):
    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def check_spec(spec):
    if Path(spec["ledger_dir"]) != LEDGER_DIR:
        raise LedgerRefusal("spec_mismatch", "ledger_dir differs from the fixed ledger")
    if spec["start_cap"] != 5 or spec["order"] != ["K5", "K1", "K2", "K3", "K4"]:
        raise LedgerRefusal("spec_mismatch", "cap or order differs from the authorization")


def authorization_doc(spec, spec_sha256):
    return {"authorization": spec["authorization"], "order": spec["order"], "start_cap": spec["start_cap"],
            "spec_sha256": spec_sha256}


def _read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise LedgerRefusal("invalid_entry", f"{path.name} is not a regular file")
        data = handle.read(65537)
    if len(data) > 65536:
        raise LedgerRefusal("invalid_entry", f"{path.name} is too large")
    try:
        doc = json.loads(data)
    except ValueError:
        raise LedgerRefusal("invalid_entry", f"{path.name} is not JSON") from None
    if not isinstance(doc, dict):
        raise LedgerRefusal("invalid_entry", f"{path.name} is not an object")
    return doc


def _write_exclusive(directory, name, doc):
    path = directory / name
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise LedgerRefusal("conflicting_entry", f"{name} already exists") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write((json.dumps(doc, indent=1, sort_keys=True) + "\n").encode())
        handle.flush()
        os.fsync(handle.fileno())
    sync_dir(directory)
    return path


def sync_dir(directory):
    """fsync a directory so entries created in it survive a crash."""
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _check_root(root):
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise LedgerRefusal("invalid_root", "ledger path is not a directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise LedgerRefusal("invalid_root", f"ledger must be owned by uid {os.getuid()} with mode 0700")


def read_state(root, spec, spec_sha256):
    """Validate every ledger entry; return {'reserved': [...], 'outcomes': {...}}.

    A missing root is an empty ledger. Raises LedgerRefusal for anything
    unknown, malformed or inconsistent.
    """
    check_spec(spec)
    state = {"reserved": [], "outcomes": {}, "exists": os.path.lexists(root)}
    if not state["exists"]:
        return state
    _check_root(root)
    reserved, outcomes, run_dirs = {}, {}, set()
    has_auth = False
    for name in sorted(os.listdir(root)):
        if name == LOCK_FILE:
            continue
        if name == AUTH_FILE:
            if _read_json(root / name) != authorization_doc(spec, spec_sha256):
                raise LedgerRefusal("authorization_mismatch", "ledger belongs to another authorization or spec")
            has_auth = True
            continue
        match = ENTRY.fullmatch(name)
        if not match:
            raise LedgerRefusal("unknown_entry", name)
        index, case, suffix = int(match.group(1)), match.group(2), match.group(3)
        if suffix == "":
            if not stat.S_ISDIR(os.lstat(root / name).st_mode):
                raise LedgerRefusal("unknown_entry", name)
            run_dirs.add((index, case))
            continue
        doc = _read_json(root / name)
        if doc.get("authorization") != spec["authorization"] or doc.get("index") != index or doc.get("case") != case:
            raise LedgerRefusal("invalid_entry", name)
        target = reserved if suffix == ".reserved" else outcomes
        if index in target:
            raise LedgerRefusal("conflicting_entry", f"two {suffix[1:]} entries for start {index:02d}")
        target[index] = doc
    if (reserved or outcomes or run_dirs) and not has_auth:
        raise LedgerRefusal("authorization_mismatch", "entries without authorization.json")
    order = spec["order"]
    if sorted(reserved) != list(range(len(reserved))):
        raise LedgerRefusal("conflicting_entry", "reservations are not contiguous")
    for index, doc in reserved.items():
        if index >= len(order) or doc["case"] != order[index]:
            raise LedgerRefusal("conflicting_entry", f"reservation {index:02d} names {doc['case']}")
    for index, doc in outcomes.items():
        if index not in reserved:
            raise LedgerRefusal("conflicting_entry", f"outcome {index:02d} without reservation")
        if doc["case"] != reserved[index]["case"]:
            raise LedgerRefusal("conflicting_entry", f"outcome {index:02d} names {doc['case']}, "
                                                     f"reservation names {reserved[index]['case']}")
    for index, case in run_dirs:
        if reserved.get(index, {}).get("case") != case:
            raise LedgerRefusal("conflicting_entry", f"run directory {index:02d}-{case} without reservation")
    state["reserved"] = [reserved[i] for i in sorted(reserved)]
    state["outcomes"] = outcomes
    return state


def previous_problem(outcome):
    """Return why an earlier start blocks the next one, or None."""
    if outcome is None:
        return "previous_teardown_ambiguous", "no outcome recorded"
    if outcome.get("teardown_verified") is not True:
        return "previous_teardown_uncertain", "teardown not affirmatively verified"
    if outcome.get("host_errors") != []:
        return "previous_start_failed", "host errors recorded"
    if outcome.get("validator_passes") is not True:
        return "previous_start_failed", "validation did not pass"
    return None


def next_start(state, spec, case):
    """Return the index the case may reserve, or raise LedgerRefusal."""
    order, cap = spec["order"], spec["start_cap"]
    count = len(state["reserved"])
    if case not in order:
        raise LedgerRefusal("unknown_case", case)
    if any(doc["case"] == case for doc in state["reserved"]):
        raise LedgerRefusal("consumed", f"{case} was already started")
    if count >= cap:
        raise LedgerRefusal("cap_reached", f"{count} of {cap} starts used")
    if order[count] != case:
        raise LedgerRefusal("out_of_order", f"next start must be {order[count]}")
    for index in range(count):
        problem = previous_problem(state["outcomes"].get(index))
        if problem:
            raise LedgerRefusal(problem[0], f"start {index:02d}: {problem[1]}")
    return count


class Reservation:
    """An exclusive, durable start reservation. Holds the ledger lock until closed."""

    def __init__(self, root, index, case, lock_fd):
        self.root, self.index, self.case, self.lock_fd = root, index, case, lock_fd
        self.name = f"{index:02d}-{case}"
        self.run_dir = root / self.name
        self.outcome_written = False

    def make_run_dir(self):
        os.mkdir(self.run_dir, 0o700)
        os.chmod(self.run_dir, 0o700)
        sync_dir(self.root)
        return self.run_dir

    def record_outcome(self, spec, outcome):
        doc = dict(outcome, authorization=spec["authorization"], index=self.index, case=self.case,
                   recorded_at=_now())
        _write_exclusive(self.root, self.name + ".outcome", doc)
        self.outcome_written = True

    def close(self):
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def _lock(root):
    fd = os.open(root / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise LedgerRefusal("busy", "another host process owns the ledger") from None
    return fd


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def reserve(root, spec, spec_sha256, case):
    """Durably reserve the next start for case before QEMU is invoked.

    Creates the root (mode 0700, parent must exist) only for the first
    reservation and syncs the parent, so the root itself is durable before
    the first reservation is written into it. Returns a Reservation that
    holds the ledger lock.
    """
    check_spec(spec)
    if not os.path.lexists(root):
        if case != spec["order"][0]:
            raise LedgerRefusal("out_of_order", f"next start must be {spec['order'][0]}")
        os.mkdir(root, 0o700)
        os.chmod(root, 0o700)
        sync_dir(Path(root).parent)
    _check_root(root)
    lock_fd = _lock(root)
    try:
        state = read_state(root, spec, spec_sha256)
        index = next_start(state, spec, case)
        if index == 0:
            # Also covers a root left by an earlier attempt that failed before reserving.
            sync_dir(Path(root).parent)
            if not os.path.exists(root / AUTH_FILE):
                _write_exclusive(root, AUTH_FILE, authorization_doc(spec, spec_sha256))
        _write_exclusive(root, f"{index:02d}-{case}.reserved",
                         {"authorization": spec["authorization"], "index": index, "case": case,
                          "reserved_at": _now(), "host_pid": os.getpid()})
    except BaseException:
        os.close(lock_fd)
        raise
    return Reservation(root, index, case, lock_fd)
