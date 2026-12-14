"""Host launcher of one Worker integration start (KVM guest).

Usage: python3 -IB whost.py <case-id>          (only after a passing preflight)

Reuses the confined trial's verified host pieces unchanged (confined/host.py:
the domain XML for t3-vm-check, the QEMU command line and its check, the
systemd scope, the HMP monitor, the gate checks, the watchdog, the paused
quit and the affirmative-absence teardown). What differs is the seed
(wseed.py), the ledger (wledger.py, live mode only, in the directory and
under the authorization of the trial in force, wtrial.py), the budget
(wbudget.py: setup 120 s, job 900 s, cleanup 60 s, watchdog 1260 s) and the
validator (wvalidate.py), which receives the host record built here.

Order of one start:

  1. preflight (preflight.py) must pass: frozen set and pins, clean checkout
     at the parent-approved revision, ledger names this case next, offline,
     launcher present. Nothing is created before it passes.
  2. compile and bind the case with a fresh gateway key, build the seed.
     Nothing up to here consumes a start.
  3. reserve the start in the ledger (revision and authorization must match
     the ledger header); from here every path writes exactly one outcome.
  4. launch QEMU paused (-S) in a t3build.slice scope; gate checks; for a
     withheld case (W01) quit the paused guest through the monitor, else
     send cont and wait under the watchdog.
  5. teardown with affirmative absence (scope, process, domain, owned
     files), copy the serial channels within their limits.
  6. verify the channel, validate with the host record, write host record,
     verdict and outcome. A dependency's service export is stored beside the
     run by the digest its signed record names.

Host facts in the record: total and cleanup seconds are measured here;
setup and job seconds come from the supervisor's signed end record (the
supervisor is trusted guest infrastructure, not the workload); the validator
refuses a missing value. Nothing the Worker or a step prints is used.

Privileged and external operations go through HostOps, so the offline test
can drive the whole sequence with a stub QEMU (an HMP emulator) and a
synthetic ledger; HostOps itself only delegates to confined/host.py.
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "confined"))
import compile as wcompile  # noqa: E402
import preflight  # noqa: E402
import records  # noqa: E402
import validate as confined_validate  # noqa: E402  (confined/validate.py: the gate names)
import wbudget  # noqa: E402
import wdomain  # noqa: E402  (the ProcessChannel frame the supervisor sends)
import wledger  # noqa: E402
import wseed  # noqa: E402
import wtrial  # noqa: E402
import wvalidate  # noqa: E402

PREFIX = "gp-wi-"
# Bounded joins for the launcher's stderr drain and the monitor drain in teardown.
DRAIN_JOIN = 5
BUILD_TMP = "/mnt/SSD_NVME_4TB/Development/Build/tmp"
QUIT_STATUS = "paused (prelaunch)"


class HostError(RuntimeError):
    pass


class HostOps:
    """External operations. Each delegates to the confined trial's verified implementation."""

    def __init__(self):
        import host as confined
        self.h = confined

    # environment
    def check_environment(self):
        self.h.check_environment()

    def no_guest_running(self):
        """No confined guest and no guest of this harness; raises when pgrep is inconclusive."""
        if not self.h.no_guest_running():
            return False
        result = self.h.run(["pgrep", "-f", "--", f"^{self.h.QEMU} -name {PREFIX}"], check=False, timeout=10)
        if result.returncode == 1 and not result.stdout.strip():
            return True
        if result.returncode == 0:
            return False
        raise HostError(f"pgrep inconclusive: exit {result.returncode}")

    def iso(self):
        pins = json.loads((self.h.FIXTURE / "pins.json").read_text())
        return self.h.CACHE / pins["guest_iso"]["path"], pins["guest_iso"]["sha256"]

    def vm_root(self):
        return self.h.VM_ROOT

    def scratch(self):
        return tempfile.mkdtemp(prefix="gp-wi.", dir=os.environ.get("TMPDIR", BUILD_TMP))

    # guest files
    def prepare_vm(self, vm, iso, seed):
        kernel, initrd = vm / "vmlinuz-linux", vm / "initramfs-linux.img"
        for member, target in (("arch/boot/x86_64/vmlinuz-linux", kernel),
                               ("arch/boot/x86_64/initramfs-linux.img", initrd)):
            with open(target, "xb") as handle:
                subprocess.run(["bsdtar", "-xOf", str(iso), member], stdout=handle, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, check=True, timeout=120)
        self.h.run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", str(vm / "seed.iso"), str(seed)],
                   timeout=300)
        with open(vm / "job.img", "xb") as handle:
            handle.truncate(self.h.JOB_DISK_BYTES)
        for serial in ("console.log", "channel.log"):
            (vm / serial).touch(mode=0o600, exist_ok=False)
        return kernel, initrd

    def define(self, name, vm, iso):
        (vm / "domain.xml").write_text(self.h.domain_xml(name, vm, iso))
        self.h.run(["virsh", "-c", "qemu:///session", "define", "--validate", str(vm / "domain.xml")], timeout=30)

    def vm_check(self, name):
        return self.h.vm_check_facts(self.h.run(["t3-vm-check", "--connect", "qemu:///session", name],
                                                check=False, timeout=60))

    def launch(self, scope, runtime, name, vm, kernel, initrd, iso):
        return subprocess.Popen(self.h.scope_command(scope, runtime + 30) +
                                self.h.qemu_command(name, vm, kernel, initrd, iso),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def monitor(self, proc):
        return self.h.Monitor(proc)

    def gate_checks(self, record, vm, iso, scope, monitor, pid, expect):
        self.h.gate_checks(record, vm, iso, scope, monitor, pid, expect)

    def quit_paused(self, proc, monitor):
        return self.h.quit_paused(proc, monitor)

    def watchdog(self, deadline, vm, scope):
        dog = self.h.Watchdog(deadline, ((vm / "channel.log", self.h.CHANNEL_LIMIT),
                                         (vm / "console.log", self.h.CONSOLE_LIMIT)),
                              lambda: self.h.run(["systemctl", "--user", "kill", "--signal=SIGKILL", "--", scope],
                                                 timeout=30))
        dog.start()
        return dog

    # teardown
    def stop_launcher(self, proc, scope, monitor, steps):
        self.h.stop_launcher(proc, scope, monitor, steps)

    def process_absent(self, pid, name):
        return self.h.process_absent(pid, name)

    def scope_absent(self, scope):
        return self.h.scope_absent(scope)

    def undefine(self, name):
        self.h.run(["virsh", "-c", "qemu:///session", "undefine", name], timeout=30)

    def domain_absent(self, name):
        return self.h.domain_absent(name)

    def copy_serial(self, source, target, limit):
        return self.h.copy_serial(source, target, limit)

    def remove_owned(self, path):
        return self.h.remove_owned(path)

    def channel_limits(self):
        return self.h.CONSOLE_LIMIT, self.h.CHANNEL_LIMIT


class Steps:
    def __init__(self):
        self.errors = {}

    def attempt(self, name, action, default=None):
        try:
            return action()
        except Exception as error:  # every teardown step runs; failures are recorded
            self.errors[name] = f"{type(error).__name__}: {error}"[:300]
            return default


def expectation(case):
    """The host cgroup values the gate requires: the confined profile's, with the case override."""
    with open(os.path.join(HERE, "..", "confined", "fixture", "profile.json")) as handle:
        profile = json.load(handle)
    expect = {k: v for k, v in profile["host_checks"][0]["expect"].items() if k != "slice"}
    for key, value in case.get("host_expect_override", {}).items():
        expect[key.replace("_", ".")] = value
    return expect


def paused_refusal(case, checks, shutdown):
    """W01: the refusal must come from exactly the overridden host values, observed differently."""
    values = (checks.get("host_cgroup") or {}).get("values") or {}
    mismatch = {key: {"expected": value, "observed": values.get(key.replace("_", "."))}
                for key, value in case.get("host_expect_override", {}).items()}
    return {"mismatch": mismatch, "status": QUIT_STATUS if shutdown.get("paused_before_quit") else None,
            "cont_sent": False, "quit": "normal" if shutdown.get("quit_sent") and
            shutdown.get("launcher_exit") == 0 else None, "launcher_exit": shutdown.get("launcher_exit")}


def run_guest(ops, case, record, run_dir, seed, budget, name):
    """Steps 4 and 5. Fills record; never raises past teardown."""
    from pathlib import Path
    errors = record["errors"]
    vm = Path(ops.vm_root()) / name
    scope = f"{name}.scope"
    iso, iso_sha = ops.iso()
    proc = monitor = pid = dog = None
    drains = {}
    vm_created = defined = False
    launched = None
    try:
        vm.mkdir(mode=0o700)
        vm_created = True
        kernel, initrd = ops.prepare_vm(vm, iso, seed)
        ops.define(name, vm, iso)
        defined = True
        record["checks"]["vm_check"] = ops.vm_check(name)
        if record["checks"]["vm_check"].get("pass") is not True:
            raise HostError("t3-vm-check did not pass; QEMU was not invoked")
        proc = ops.launch(scope, budget["watchdog"], name, vm, kernel, initrd, iso)
        launched = time.monotonic()
        # A monitor command must never block on a full stdin pipe; a refused write becomes an error.
        os.set_blocking(proc.stdin.fileno(), False)
        # QEMU's stderr is drained so a chatty launcher can never block; only the byte count is kept.
        drains["stderr"] = CountDrain(proc.stderr, record)
        drains["stderr"].start()
        monitor = ops.monitor(proc)
        if monitor.read_until(rb"\(qemu\) ", 20) is None:
            raise HostError("QEMU monitor missing")
        text = (vm / "qemu.pid").read_text().strip() if (vm / "qemu.pid").exists() else ""
        pid = int(text) if text.isdigit() else None
        if pid is None:
            raise HostError("QEMU pidfile missing")
        ops.gate_checks(record, vm, iso, scope, monitor, pid, record["host_expect"])
        checks = record["checks"]
        failed = [c for c in confined_validate.GATE if checks.get(c, {}).get("pass") is not True]
        serial = checks.get("serial_before_permit")
        withhold = case.get("permit") == "withhold"
        # The confined gate passes when either disk limit is finite; this harness needs both decimal ceilings.
        io_problems = wvalidate.io_ceiling_problems((checks.get("host_parent_io") or {}).get("limits"))
        if io_problems:
            errors.append(f"host_io_unproved: {','.join(io_problems)}")
        if withhold or failed or io_problems or serial != {"console": 0, "channel": 0}:
            record["permit"] = "withheld"
            shutdown = ops.quit_paused(proc, monitor)
            record["shutdown"] = shutdown
            if withhold:
                record["paused_refusal"] = paused_refusal(case, checks, shutdown)
                if failed != ["host_cgroup"]:
                    errors.append(f"unexpected gate result: {failed}")
            elif failed or serial != {"console": 0, "channel": 0}:
                errors.append(f"gate refused: {failed or 'serial output before permit'}")
        else:
            ack = monitor.command("cont")
            record["permit"] = "sent"
            record["permit_ack"] = ack is not None
            if ack is None:
                raise HostError("QEMU did not acknowledge cont")
            dog = ops.watchdog(launched + budget["watchdog"], vm, scope)
            if hasattr(monitor, "drain"):
                # Nothing reads QEMU's stdout while the guest runs; the drain keeps it from filling.
                drains["monitor_stop"] = threading.Event()
                drains["monitor"] = threading.Thread(target=monitor.drain, args=(drains["monitor_stop"],),
                                                     daemon=True)
                drains["monitor"].start()
            try:
                record["launcher_exit"] = proc.wait(timeout=max(1.0, launched + budget["watchdog"] + 60 -
                                                                time.monotonic()))
            except subprocess.TimeoutExpired:
                errors.append("guest exceeded its runtime")
            dog.stop.set()
            dog.join(timeout=5)
            record["watchdog_fired"] = bool(dog.tripped)
            if dog.tripped:
                errors.append(f"watchdog: {dog.reason}")
    except Exception as error:  # teardown below runs for every failure
        errors.append(f"{type(error).__name__}: {error}"[:300])
    finally:
        if dog is not None:
            dog.stop.set()
        if "monitor" in drains:
            drains["monitor_stop"].set()
            drains["monitor"].join(DRAIN_JOIN)
            if drains["monitor"].is_alive():
                # Two readers could split a reply: teardown stops the scope instead of using the monitor.
                errors.append(f"monitor drain did not stop within {DRAIN_JOIN} s")
                monitor = None
        teardown(ops, record, run_dir, proc, monitor, pid, name, scope, vm, vm_created, defined, iso, iso_sha,
                 drains.get("stderr"))
    if launched is not None:
        record["guest_wall_seconds"] = round(time.monotonic() - launched, 3)


class CountDrain(threading.Thread):
    """Counts and discards the launcher's stderr; polls a stop event so teardown can always end it.

    It never closes the stream: teardown closes it only after the join, so
    the descriptor cannot be reused while this thread may still read it.
    """

    def __init__(self, stream, record):
        super().__init__(daemon=True)
        self.fd = stream.fileno()
        self.record = record
        self.stop = threading.Event()
        record["launcher_stderr_bytes"] = 0

    def run(self):
        try:
            while not self.stop.is_set():
                ready, _, _ = select.select([self.fd], [], [], 0.2)
                if not ready:
                    continue
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    return
                self.record["launcher_stderr_bytes"] += len(chunk)
        except (OSError, ValueError):
            return


def teardown(ops, record, run_dir, proc, monitor, pid, name, scope, vm, vm_created, defined, iso, iso_sha,
             stderr_drain=None):
    begin = time.monotonic()
    steps = Steps()
    facts = {}
    steps.attempt("stop_launcher", lambda: ops.stop_launcher(proc, scope, monitor, steps))
    stderr_open = False
    if stderr_drain is not None:
        stderr_drain.stop.set()
        stderr_drain.join(DRAIN_JOIN)
        if stderr_drain.is_alive():
            steps.errors["stderr_drain"] = f"did not stop within {DRAIN_JOIN} s"
            stderr_open = True
    if proc is not None:
        for stream in (proc.stdin, proc.stdout, None if stderr_open else proc.stderr):
            steps.attempt("close_pipes", lambda s=stream: s and s.close())
    if pid is None and proc is not None:
        pid = proc.pid
    facts["process_absent"] = steps.attempt("process_absent", lambda: ops.process_absent(pid, name), False)
    facts["scope_absent"] = steps.attempt("scope_absent", lambda: ops.scope_absent(scope), False)
    stopped = facts["process_absent"] and facts["scope_absent"]
    console_limit, channel_limit = ops.channel_limits()
    record["serial_bytes"] = {}
    record["serial_complete"] = {}
    for serial, target, limit, key in (("console.log", "console.log", console_limit, "console"),
                                       ("channel.log", "channel.bin", channel_limit, "channel")):
        if vm_created and os.path.lexists(vm / serial):
            copied = steps.attempt(f"copy_{key}", lambda s=serial, t=target, n=limit:
                                   ops.copy_serial(vm / s, os.path.join(run_dir, t), n))
            record["serial_bytes"][key] = copied.get("bytes") if copied and stopped else None
            record["serial_complete"][key] = bool(copied and stopped and copied.get("complete") is True)
        else:
            record["serial_bytes"][key] = None
            record["serial_complete"][key] = False
    if defined:
        steps.attempt("undefine", lambda: ops.undefine(name))
    facts["domain_absent"] = steps.attempt("domain_absent", lambda: ops.domain_absent(name), False)
    owned = True
    if vm_created:
        if stopped and facts["domain_absent"]:
            owned = steps.attempt("remove_vm_dir", lambda: ops.remove_owned(vm), False)
        else:
            owned = False
            record["vm_dir_retained"] = "QEMU, its scope or domain not proven absent"
    facts["owned_removed"] = bool(owned) and not os.path.lexists(vm)
    after = steps.attempt("iso_after", lambda: wseed.sha256_file(iso))
    if after != iso_sha:
        record["errors"].append("ISO digest changed or unreadable after the run")
    record["teardown"] = facts
    record["teardown_step_errors"] = dict(steps.errors)
    for key, error in steps.errors.items():
        record["errors"].append(f"teardown {key}: {error}"[:200])
    record["seconds"]["cleanup"] = round(time.monotonic() - begin, 3)


def read_channel(run_dir, key, run_id):
    return wvalidate.read_channel(run_dir, key, run_id)


def store_export(verified, run_dir):
    """Reassemble the signed export chunks, check them against the summary record and store them durably.

    Returns {stored, sha256, size} for the host record, or None when the
    records do not hold exactly one complete export. The file is fsynced
    with its directory before the validator sees the facts, so a pass for a
    producer always has its export on disk.
    """
    exports = [r for r in verified if r.get("kind") == "service_export"]
    chunks = [r for r in verified if r.get("kind") == "service_export_chunk"]
    if len(exports) != 1 or [c.get("index") for c in chunks] != list(range(len(chunks))) or \
            exports[0].get("chunks") != len(chunks):
        return None
    try:
        data = b"".join(base64.b64decode(c["data"], validate=True) for c in chunks)
    except (KeyError, TypeError, ValueError):
        return None
    digest = hashlib.sha256(data).hexdigest()
    if digest != exports[0].get("sha256") or len(data) != exports[0].get("size"):
        return None
    path = os.path.join(run_dir, "service-export.tar")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    sync_dir(run_dir)
    return {"stored": True, "sha256": digest, "size": len(data)}


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def job_frame(seed):
    """Size and digest of the job frame the supervisor will send, from the seed's bound job message."""
    path = os.path.join(seed, "job.json")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        data = wdomain.frame(wdomain.MESSAGE_JOB, handle.read())
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# Reasons that describe what the workload or the services did, observed with complete evidence: a clean
# semantic mismatch, recorded while the sequence continues (W09's legacy protocol and W11's missing launch
# are expected ones). Every other reason means missing or contradictory proof, and it stops the sequence,
# as do a host error, a missing verdict and unverified cleanup.
SEMANTIC_PREFIXES = ("launch_outcome:", "launch_kind:", "launch_template:", "launch_script:", "launch_entry:",
                     "launch_entry_path:", "launch_stage:", "missing_launch:", "unexpected_launch:",
                     "command_file:", "workspace:", "workspace_present:", "gateway_missing:", "gateway_forbidden:",
                     "legacy_protocol:", "launch_refused:", "transfer_failed:", "checkout_credentials:")
SEMANTIC_REASONS = {"service_state", "job_result_mismatch", "cache_lookup_result"}


def integrity_fault(verdict, record):
    if verdict is None or record["errors"]:
        return True
    return any(not (r in SEMANTIC_REASONS or r.startswith(SEMANTIC_PREFIXES)) for r in verdict["reasons"])


def write_exclusive(path, doc):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(doc, handle, indent=1, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def import_source(ledger, cases, case):
    """(path, digest) of the source case's export, from its outcome detail and its run directory."""
    source = case.get("imports_service_state")
    if not source:
        return None
    outcome = ledger.outcome(source)
    if not outcome or outcome.get("verdict") != "pass":
        raise HostError(f"import source {source} has no passing outcome")
    detail = outcome.get("detail") or {}
    path = os.path.join(ledger.directory, wledger.RUNS, detail.get("run_dir", ""), "service-export.tar")
    if not detail.get("service_export_sha256") or not os.path.isfile(path):
        raise HostError(f"import source {source} has no stored export")
    return path, detail["service_export_sha256"]


def start(case_id, ops=None, ledger_dir=None, synthetic=False, preflight_fn=None, compile_fn=None,
          seed_fn=None, revision=None):
    """Run one reserved start. Returns the summary printed for the parent.

    The keyword arguments are test seams: the offline stub test passes a
    synthetic ledger directory, stub operations and fake compile and seed
    steps. Production passes none of them: the ledger is the live directory
    of the trial in force (wtrial.py) and preflight must pass.
    """
    ops = ops or HostOps()
    cases = wcompile.load_cases()
    case = dict(cases["cases"][case_id], id=case_id)
    budget = wbudget.effective()
    trial = wtrial.active()
    live = trial["ledger_dir"]
    ledger_dir = ledger_dir or live
    ledger = wledger.Ledger(ledger_dir, cases, live, synthetic,
                            closed_dirs=[closed["ledger_dir"] for closed in trial["closed"]])
    check = (preflight_fn or preflight.preflight)(case_id, ledger_dir)
    if not check.get("ok"):
        return {"case": case_id, "refused": "preflight", "problems": check.get("problems")}
    revision = revision or check["revision"]
    ops.check_environment()
    if not ops.no_guest_running():
        raise HostError("another guest of this harness is running; one VM at a time")
    run_id = secrets.token_hex(16)
    run_key, gateway_key = secrets.token_bytes(32), secrets.token_bytes(32)
    name = f"{PREFIX}{case_id.lower()}-{secrets.token_hex(4)}"
    iso, iso_sha = ops.iso()
    if wseed.sha256_file(iso) != iso_sha:
        raise HostError("guest ISO digest differs from its pin; nothing reserved")
    scratch = ops.scratch()
    with ledger:
        # A fresh ledger gets its header only when an entry follows, so a preparation that fails before the
        # reservation leaves the directory as it was.
        fresh = not os.path.exists(os.path.join(ledger_dir, "ledger.json"))
        if not fresh:
            ledger.next_case()
        source = cases["dependencies"].get(case_id)
        if source and (fresh or (ledger.outcome(source) or {}).get("verdict") != "pass"):
            # The skip is recorded before anything is compiled or imported; it consumes no start.
            ops.remove_owned(scratch)
            if fresh:
                ledger.init(revision)
            status = ledger.reserve(case_id, revision, cases["authorization"], run_id=run_id)
            if status != "skipped":
                raise HostError(f"dependency {source} did not pass but the ledger did not skip {case_id}")
            return {"case": case_id, "skipped": True}
        try:
            withheld = case.get("permit") == "withhold"
            compiled = compile_dir = None
            source_import = None if fresh else import_source(ledger, cases, case)
            seed = os.path.join(scratch, "seed")
            os.mkdir(seed, 0o700)
            if not withheld:
                compile_dir = os.path.join(scratch, "compile")
                compiled = (compile_fn or wcompile.compile_case)(case_id, compile_dir, gateway_key)
                if not compiled.get("admitted"):
                    raise HostError("case not admitted after compile")
                seed_facts = (seed_fn or wseed.build)(case_id, seed, scratch, run_id, revision, run_key,
                                                      gateway_key, compiled, compile_dir, source_import)
            else:
                # W01 never boots past the paused gate; the seed carries only the boot entry point.
                seed_facts = (seed_fn or withheld_seed)(case_id, seed, run_key)
            if fresh:
                ledger.init(revision)
            status = ledger.reserve(case_id, revision, cases["authorization"], run_id=run_id)
        except BaseException:
            ops.remove_owned(scratch)
            raise
        if status == "skipped":
            ops.remove_owned(scratch)
            return {"case": case_id, "skipped": True}
        return run_reserved(ops, ledger, case, cases, budget, run_id, run_key, compiled, seed_facts, seed,
                            scratch, name, source_import[1] if source_import else None)


def withheld_seed(case_id, seed, run_key):
    shutil.copyfile(os.path.join(HERE, "wsupervisor.py"), os.path.join(seed, "supervisor.py"))
    return {"inputs": {"supervisor.py": wseed.sha256_file(os.path.join(seed, "supervisor.py"))}}


def run_reserved(ops, ledger, case, cases, budget, run_id, run_key, compiled, seed_facts, seed, scratch, name,
                 import_sha=None):
    """Steps 4 to 6 for a reserved start. Every path ends in exactly one outcome or a pending reservation.

    Scratch is removed and the export stored before the verdict is computed,
    so the validator sees the final cleanup and durability facts. If writing
    the evidence fails afterwards, an "unknown" outcome that stops the
    sequence is attempted; if even that fails the reservation stays without
    an outcome, which the ledger treats as a stop.
    """
    started = time.monotonic()
    case_id = case["id"]
    reservation = ledger.reservation(case_id)
    run_dir = ledger.run_dir(case_id, run_id)
    record = {"format": "worker-integration.host.v1", "authorization": cases["authorization"], "case": case_id,
              "run_id": run_id, "reservation": reservation, "errors": [], "seconds": {}, "watchdog_fired": False,
              "permit": None, "checks": {}, "host_expect": expectation(case), "seed": seed_facts,
              "vm_name_digest": hashlib.sha256(name.encode()).hexdigest()[:16], "job_frame": job_frame(seed)}
    if import_sha:
        record["service_import_sha256"] = import_sha
    verdict = None
    verified, problems = [], []
    try:
        write_exclusive(os.path.join(run_dir, "run.key.json"), {"key": run_key.hex()})
        if compiled is not None:
            write_exclusive(os.path.join(run_dir, "compile.json"), compiled)
        run_guest(ops, case, record, run_dir, seed, budget, name)
        verified, problems = read_channel(run_dir, run_key, run_id)
        ends = [r for r in verified if r.get("kind") == "end"]
        guest_seconds = ends[-1].get("seconds", {}) if len(ends) == 1 else {}
        for key in ("setup", "job"):
            if isinstance(guest_seconds.get(key), (int, float)):
                record["seconds"][key] = guest_seconds[key]
    except Exception as error:  # a crash still produces an outcome
        record["errors"].append(f"{type(error).__name__}: {error}"[:300])
    removed = False
    try:
        removed = ops.remove_owned(scratch)
    except Exception as error:
        record["errors"].append(f"scratch: {type(error).__name__}: {error}"[:200])
    record["teardown"] = dict(record.get("teardown") or {}, owned_removed=bool(
        (record.get("teardown") or {}).get("owned_removed")) and bool(removed) and not os.path.lexists(scratch))
    if case.get("exports_service_state"):
        try:
            record["service_export"] = store_export(verified, run_dir)
        except OSError as error:
            record["errors"].append(f"export: {type(error).__name__}: {error}"[:200])
    record["seconds"]["total"] = round(time.monotonic() - started, 3)
    try:
        verdict = wvalidate.validate(case, verified, problems, record, compiled, reservation, run_id, budget,
                                     cases["authorization"])
    except Exception as error:
        record["errors"].append(f"validate: {type(error).__name__}: {error}"[:300])
    host_cleanup = all(record["teardown"].get(k) is True for k in wvalidate.HOST_TEARDOWN_KEYS)
    guest_end = [r for r in verified if r.get("kind") == "end"]
    teardown_verified = host_cleanup and (case.get("permit") == "withhold" or
                                          (len(guest_end) == 1 and guest_end[0].get("teardown_verified") is True))
    as_expected = bool(verdict and verdict["as_expected"])
    stop = integrity_fault(verdict, record)
    detail = {"run_dir": os.path.basename(run_dir), "reasons": verdict["reasons"] if verdict else None,
              "errors": list(record["errors"])[:20]}
    export = record.get("service_export")
    if export and verdict and verdict["verdict"] == "pass":
        detail["service_export_sha256"] = export["sha256"]
    try:
        write_exclusive(os.path.join(run_dir, "host-record.json"), record)
        if verdict is not None:
            write_exclusive(os.path.join(run_dir, "verdict.json"), verdict)
    except OSError as error:
        record["errors"].append(f"evidence: {type(error).__name__}: {error}"[:200])
        detail["errors"] = list(record["errors"])[:20]
        ledger.record_outcome(case_id, "unknown", True, detail, host_cleanup=host_cleanup,
                              teardown_verified=teardown_verified, run_id=run_id)
        return {"case": case_id, "run_dir": run_dir, "verdict": None, "as_expected": False,
                "host_cleanup": host_cleanup, "teardown_verified": teardown_verified, "errors": record["errors"]}
    ledger.record_outcome(case_id, verdict["verdict"] if verdict else "unknown", stop, detail,
                          host_cleanup=host_cleanup, teardown_verified=teardown_verified, run_id=run_id)
    return {"case": case_id, "run_dir": run_dir, "verdict": verdict["verdict"] if verdict else None,
            "as_expected": as_expected, "host_cleanup": host_cleanup, "teardown_verified": teardown_verified,
            "errors": record["errors"], "stop": stop}


def revalidate_run(run_dir, case_id, cases=None):
    """Recheck a saved run from its files alone (wvalidate.revalidate_run owns it; kept for callers)."""
    return wvalidate.revalidate_run(run_dir, case_id, cases)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("case")
    options = parser.parse_args(argv)
    os.umask(0o077)
    try:
        summary = start(options.case)
    except (HostError, wledger.LedgerRefused, wseed.SeedError, subprocess.SubprocessError, OSError) as error:
        print(json.dumps({"case": options.case, "refused": f"{type(error).__name__}: {error}"[:300]}))
        return 2
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0 if summary.get("as_expected") and summary.get("teardown_verified") else 1


if __name__ == "__main__":
    sys.exit(main())
