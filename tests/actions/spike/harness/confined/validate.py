"""Confined prototype evidence validator (clean-trial revision).

Input: the host record written by host.py, the bytes of the supervisor-only
serial channel, the per-run key, and the frozen fixtures with the clean-trial
variant from clean.py. Output: a verdict with a job result and the reasons
behind it. Workload stdout, workspace claims and the console serial port are
never read.

Every problem becomes a reason with a stable prefix (see
fixture/negative.json for the frozen ones). Any reason makes the job result
'rejected'. A case passes when the job result and the reason set equal the
frozen expectation. Missing or unreadable values are never treated as zero,
absent or successful. Host records older than HOST_RECORD_FORMAT are refused,
so the exploratory 13 December records cannot be certified by this revision.

  python3 -IB validate.py EVIDENCE_DIR CASE [--summary OUT.json]
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clean  # noqa: E402
import records  # noqa: E402

FIXTURE = clean.FIXTURE
TEARDOWN_KEYS = ("qemu_absent", "scope_absent", "domain_absent", "vm_dir_absent", "scratch_absent", "iso_unchanged")
GATE = ("vm_check", "qemu_binary", "qemu_devices", "host_cgroup", "host_parent_io", "vm_state_location",
        "qemu_paused")
SEED_INPUTS = {"supervisor_sha256": "supervisor.py", "policy_sha256": "policy.py", "records_sha256": "records.py",
               "broker_client_sha256": "gp-broker", "gp_enter_sha256": "gp_enter"}
STEP_KINDS = ("step_exec", "step_wait", "step_launch_failed", "step_cleanup", "step_effects", "limits",
              "protection")
KNOWN_KINDS = {"start", "phase", "setup", "step_launch", "broker", "service", "step_skipped", "workload_root",
               "teardown", "supervisor_error", "broker_error", "record_oversize", "diagnostic", "end", *STEP_KINDS}
FAULT_KINDS = ("supervisor_error", "broker_error", "record_oversize")
# Bring-up phases the supervisor reports before setup, in this order.
PHASES = ("dirs", "mkfs", "workload_tree", "docker_extract", "dockerd", "holder")
CAP = re.compile(r"[0-9a-f]{16}")
DIGITS = re.compile(r"[0-9]{1,12}")


def load_fixtures():
    return clean.load_cases(), clean.load_profile()


def subset(expected, observed):
    """True when every expected key has an equal value in observed."""
    return isinstance(observed, dict) and all(observed.get(k) == v for k, v in expected.items())


def count(value):
    """Parse a non-negative counter read from a cgroup file; None when missing or malformed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and DIGITS.fullmatch(value):
        return int(value)
    return None


def expected_host_limits(profile, case):
    expect = {k: v for k, v in profile["host_checks"][0]["expect"].items() if k != "slice"}
    return expect, dict(expect, **case.get("host_expect_override", {}))


def expected_plan_sha256(case_id, run_id, cases, profile):
    document = clean.plan_document(case_id, run_id, clean.seed_packages(), cases=cases, profile=profile)
    return hashlib.sha256(clean.plan_bytes(document)).hexdigest()


def check_host(host, case_id, case, cases, profile, spec, reasons):
    """Host-side checks that apply to every case. Returns the expected plan digest."""
    if host.get("format") != clean.HOST_RECORD_FORMAT:
        reasons.append(f"host_record_format:{host.get('format')}")
    if host.get("authorization") != spec["authorization"]:
        reasons.append("host_record_authorization")
    if host.get("case") != case_id or host.get("label") != f"clean-{case_id}":
        reasons.append(f"case_mismatch:{host.get('case')}/{host.get('label')}")
    inputs = host.get("inputs") or {}
    if inputs.get("spec_sha256") != clean.SPEC_SHA256 or inputs.get("manifest_sha256") != \
            spec["base_manifest"]["sha256"]:
        reasons.append("inputs_mismatch")
    run_id = host.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        reasons.append("host_record_run_id")
        run_id = ""
    errors = host.get("host_errors")
    if errors != []:
        reasons.append("host_error:" + (json.dumps(errors)[:120] if errors is not None else "missing"))
    if host.get("step_errors") != {}:
        reasons.append("host_error:teardown " + json.dumps(host.get("step_errors"))[:120])
    profile_expect, case_expect = expected_host_limits(profile, case)
    if host.get("host_expect") != case_expect:
        reasons.append("host_expect_mismatch")
    checks = host.get("checks") or {}
    cgroup = checks.get("host_cgroup") or {}
    if cgroup.get("values") != profile_expect or cgroup.get("in_t3build_slice") is not True:
        reasons.append("host_limits:" + json.dumps(cgroup.get("values"), sort_keys=True))
    teardown = host.get("teardown") or {}
    missing = [k for k in TEARDOWN_KEYS if teardown.get(k) is not True]
    if missing:
        reasons.append("teardown:" + ",".join(missing))
    for port in ("console_serial", "channel_serial"):
        facts = host.get(port)
        if not isinstance(facts, dict) or facts.get("complete") is not True or count(facts.get("bytes")) is None:
            reasons.append(f"{port.split('_')[0]}_truncated")
    plan_sha = expected_plan_sha256(case_id, run_id, cases, profile) if run_id else None
    seed = host.get("seed") or {}
    if plan_sha is None or seed.get("plan_sha256") != plan_sha:
        reasons.append("plan_mismatch:host")
    want_steps = {step["script"]: step["sha256"] for step in clean.case_plan(case_id, spec, cases)}
    if seed.get("steps") != want_steps:
        reasons.append("script_mismatch:seed")
    return plan_sha


def check_permit_sent(host, reasons):
    permit = host.get("permit") or {}
    checks = host.get("checks") or {}
    failed = [c for c in GATE if (checks.get(c) or {}).get("pass") is not True]
    before = checks.get("serial_before_permit")
    if not permit.get("verified") or failed or before != {"console": 0, "channel": 0}:
        reasons.append("permit_unverified:" + ",".join(failed or ["serial_or_flag"]))
    if permit.get("cont_ack") is not True:
        reasons.append("permit_unverified:cont_ack")
    if host.get("shutdown") is not None:
        reasons.append("host_run:shutdown recorded for a resumed guest")
    if host.get("timed_out") is not False or host.get("qemu_exit") != 0 or \
            (host.get("watchdog") or {}).get("tripped") is not False:
        reasons.append("host_run:" + json.dumps({"timed_out": host.get("timed_out"), "qemu_exit": host.get("qemu_exit"),
                                                 "watchdog": host.get("watchdog")}, sort_keys=True)[:160])


def check_permit_withheld(host, channel, observed, reasons):
    """The withheld case must show the one expected refusal and a guest that never ran."""
    permit = host.get("permit") or {}
    checks = host.get("checks") or {}
    if permit.get("refused") != ["host_cgroup"]:
        reasons.append("permit_refusal:" + json.dumps(permit.get("refused")))
    cgroup = checks.get("host_cgroup") or {}
    if cgroup.get("pass") is not False:
        reasons.append("permit_refusal:host_cgroup_not_failed")
    others = [c for c in GATE if c != "host_cgroup" and (checks.get(c) or {}).get("pass") is not True]
    if others:
        reasons.append("permit_refusal:other_gates " + ",".join(others))
    actual, expected = cgroup.get("values") or {}, host.get("host_expect") or {}
    differing = sorted(k for k in set(actual) | set(expected) if actual.get(k) != expected.get(k))
    if differing != ["pids.max"] or actual.get("pids.max") != "512" or expected.get("pids.max") != "256":
        reasons.append("permit_refusal:mismatch " + ",".join(differing))
    if checks.get("serial_before_permit") != {"console": 0, "channel": 0}:
        reasons.append("permit_refusal:serial_before_permit")
    if permit.get("verified") is not False or permit.get("cont_ack") is not None:
        reasons.append("permit_refusal:flags")
    # A withheld permit counts only when the still-paused guest was quit
    # through the monitor and the launcher then exited 0 by itself. A crash,
    # a forced stop or a timeout is a failed start, not a refusal.
    shutdown = host.get("shutdown") or {}
    if shutdown.get("method") != "monitor_quit" or shutdown.get("paused_before_quit") is not True \
            or shutdown.get("quit_sent") is not True or shutdown.get("launcher_exit") != 0 \
            or host.get("qemu_exit") != 0 or host.get("timed_out") is not False \
            or (host.get("watchdog") or {}).get("tripped") is not False:
        reasons.append("permit_refusal:shutdown " + json.dumps(
            {"shutdown": host.get("shutdown"), "qemu_exit": host.get("qemu_exit"), "timed_out": host.get("timed_out"),
             "watchdog": host.get("watchdog")}, sort_keys=True)[:200])
    observed.update(permit="refused", cont_sent=permit.get("cont_sent"),
                    serial_console_bytes=(host.get("console_serial") or {}).get("bytes"),
                    supervisor_channel_bytes=(host.get("channel_serial") or {}).get("bytes"))
    if observed["serial_console_bytes"] != 0 or observed["supervisor_channel_bytes"] != 0 or channel:
        reasons.append("permit_unverified:guest_output_without_permit")


def check_confinement(step, facts, profile, holder_net):
    """Return a list of failed confinement facts for one step_exec."""
    want = profile["supervisor_checks"]["confinement_expect"]
    bad = []
    if not isinstance(facts, dict):
        return ["missing"]
    for key in ("uid_map", "gid_map"):
        if facts.get(key) != want[key]:
            bad.append(key)
    # net is expected to differ from the supervisor's: it must equal the
    # holder's namespace instead, which net_is_holder checks.
    if [n for n in facts.get("ns_differs", []) if n != "net"] != sorted(want["namespaces_differ_from_supervisor"]):
        bad.append("ns_differs")
    if facts.get("net_is_holder") is not True:
        bad.append("net")
    if facts.get("pid_ns_shared") is not True:
        bad.append("pid")
    if facts.get("cgroup") != want["cgroup"].replace("<step>", step):
        bad.append("cgroup")
    if facts.get("no_new_privs") != want["no_new_privs"]:
        bad.append("no_new_privs")
    cap_eff, cap_bnd = facts.get("cap_eff"), facts.get("cap_bnd")
    if not (isinstance(cap_eff, str) and CAP.fullmatch(cap_eff) and isinstance(cap_bnd, str)
            and CAP.fullmatch(cap_bnd)):
        bad.append("caps_invalid")
    elif want["cap_eff_equals_cap_bnd"] and cap_eff != cap_bnd:
        bad.append("caps")
    if facts.get("outer_uid") != int(want["uid_map"].split()[1]):
        bad.append("outer_uid")
    if not isinstance(facts.get("dev"), list) or not set(facts["dev"]) <= set(want["dev_entries_allowed"]):
        bad.append("dev")
    roots = [r.replace("<step>", step) for r in want["job_disk_mount_roots_allowed"]]
    mounts = facts.get("mounts")
    for mount in mounts if isinstance(mounts, list) else []:
        source, root, point, fstype = (mount.get("source", ""), mount.get("root", ""),
                                       mount.get("point", ""), mount.get("fstype", ""))
        text = " ".join((source, root, point, fstype))
        if source in ("/dev/vda", "/dev/sr0") or fstype == "sysfs" or "docker.sock" in text or "/run/gp-sup" in text \
                or root.startswith("/gp-sup"):
            bad.append("mount:" + point)
        elif source == "/dev/vdb" and not any(root == r or root.startswith(r + "/") for r in roots):
            bad.append("mount_root:" + point)
    if not mounts or not isinstance(mounts, list):
        bad.append("mounts_missing")
    return bad


def match_effects(step, expected, effects, reasons):
    if effects is None:
        reasons.append(f"effect_mismatch:{step}:missing")
        return
    for area in ("workspace", "out"):
        observed = effects.get(area)
        if not isinstance(observed, dict):
            reasons.append(f"effect_mismatch:{step}:{area}")
            continue
        if "__truncated__" in observed:
            reasons.append(f"effect_truncated:{step}:{area}")
        for path, facts in expected.get(area, {}).items():
            if not subset(facts, observed.get(path)):
                reasons.append(f"effect_mismatch:{step}:{area}/{path}")
        if area == "out" and expected.get("out_exact"):
            files = {p for p, f in observed.items() if isinstance(f, dict) and f.get("type") == "file"}
            if files != set(expected.get("out", {})):
                reasons.append(f"effect_mismatch:{step}:out_exact")
    for path in expected.get("workspace_absent", []):
        if path in (effects.get("workspace") or {}):
            reasons.append(f"effect_mismatch:{step}:workspace_absent/{path}")


def step_outcome(entry):
    if "wait" in entry:
        wait = entry["wait"]
        if wait.get("outcome") == "exited":
            return {"outcome": "exited", "code": wait.get("code")}
        if wait.get("outcome") == "signaled":
            return {"outcome": "signaled", "signal": wait.get("signal"), "initiated": wait.get("initiated")}
        return {"outcome": wait.get("outcome")}
    if "launch_failed" in entry:
        return {"outcome": "launch_failed", "errno": entry["launch_failed"].get("errno")}
    return {"outcome": "missing"}


class Sequence:
    """Walks the verified records once and enforces the required order.

    Per step the order is launch, then exec and wait or a failed launch, then
    exactly one cleanup, effects, limits and protection record, then service
    checks. Broker records belong between exec and cleanup of the active step.
    setup comes once before the first launch; workload_root, teardown and
    end come once after the last step.
    """

    def __init__(self, plan_ids, launch_ids, reasons):
        self.plan_ids, self.launch_ids, self.reasons = plan_ids, launch_ids, reasons
        self.steps, self.order = {}, []
        self.single = {}
        self.current = None
        self.after_steps = False
        self.broker, self.services = [], []
        self.phases = []

    def once(self, kind, record):
        if kind in self.single:
            self.reasons.append(f"duplicate_record:{kind}")
            return
        self.single[kind] = record

    def feed(self, index, r):
        kind, sid = r.get("kind"), r.get("step")
        if index == 0 and kind != "start":
            self.reasons.append("order:start is not the first record")
        if kind not in KNOWN_KINDS:
            self.reasons.append(f"unknown_record:{kind}")
        elif kind in FAULT_KINDS:
            self.reasons.append(f"{kind}:" + str(r.get("error") or r.get("record_kind"))[:80])
        elif kind == "end":
            if "end" in self.single:
                self.reasons.append("duplicate_record:end")
            self.single.setdefault("end", r)
        elif kind == "phase":
            if "setup" in self.single or self.order or "start" not in self.single:
                self.reasons.append(f"order:phase {r.get('name')}")
            self.phases.append(r)
        elif kind in ("start", "setup"):
            if kind == "setup" and self.order:
                self.reasons.append("order:setup after a step")
            if kind == "start" and index != 0:
                self.reasons.append("order:start")
            self.once(kind, r)
        elif kind in ("workload_root", "teardown"):
            self.close_current()
            self.after_steps = True
            if kind == "teardown" and "workload_root" not in self.single:
                self.reasons.append("order:teardown before workload_root")
            self.once(kind, r)
        elif kind == "step_skipped":
            self.reasons.append(f"step_skipped:{sid}")
        elif kind == "step_launch":
            self.launch(sid, r)
        elif kind in STEP_KINDS:
            self.step_record(kind, sid, r)
        elif kind == "broker":
            entry = self.steps.get(sid)
            if sid is None or entry is None or self.order[-1] != sid or "exec" not in entry \
                    or "step_cleanup" in entry:
                self.reasons.append(f"broker_mismatch:unattributed {r.get('n')}")
            self.broker.append(r)
        elif kind == "service":
            after = r.get("checked_after")
            entry = self.steps.get(after)
            if entry is None or "protection" not in entry or self.after_steps or self.order[-1] != after:
                self.reasons.append(f"order:service {r.get('name')}")
            self.services.append(r)

    def close_current(self):
        if self.current is not None:
            self.reasons.append(f"incomplete_step:{self.current}")
            self.current = None

    def launch(self, sid, r):
        if self.after_steps:
            self.reasons.append(f"order:launch {sid} after teardown")
        if "setup" not in self.single:
            self.reasons.append(f"order:launch {sid} before setup")
        if sid not in self.plan_ids:
            self.reasons.append(f"unauthorized_step:{sid}")
        if sid in self.steps:
            self.reasons.append(f"repeated_launch:{sid}")
            return
        if self.current is not None:
            self.reasons.append(f"order:launch {sid} while {self.current} active")
        if self.order and "protection" not in self.steps[self.order[-1]]:
            self.reasons.append(f"order:launch {sid} before {self.order[-1]} finished")
        self.steps[sid] = {"launch": r}
        self.order.append(sid)
        self.current = sid

    def step_record(self, kind, sid, r):
        entry = self.steps.get(sid)
        if entry is None:
            self.reasons.append(f"order:{kind} {sid} before launch")
            return
        if self.order[-1] != sid:
            self.reasons.append(f"order:{kind} {sid} after a later launch")
        if kind == "step_exec":
            if self.current != sid or "exec" in entry or "launch_failed" in entry:
                self.reasons.append(f"order:exec {sid}")
            if "exec" in entry:
                self.reasons.append(f"duplicate_record:step_exec:{sid}")
                return
            entry["exec"] = r
            return
        if kind == "step_wait":
            if "exec" not in entry:
                self.reasons.append(f"wait_without_exec:{sid}")
            if self.current != sid or "wait" in entry:
                self.reasons.append(f"order:wait {sid}")
            if "wait" in entry:
                self.reasons.append(f"duplicate_record:step_wait:{sid}")
                return
            entry["wait"] = r
            self.current = None
            return
        if kind == "step_launch_failed":
            if "exec" in entry or self.current != sid:
                self.reasons.append(f"order:launch_failed {sid}")
            if "launch_failed" in entry:
                self.reasons.append(f"duplicate_record:step_launch_failed:{sid}")
                return
            entry["launch_failed"] = r
            self.current = None
            return
        if self.current == sid:
            self.reasons.append(f"order:{kind} {sid} before wait")
        previous = {"step_cleanup": None, "step_effects": "step_cleanup", "limits": "step_effects",
                    "protection": "limits"}[kind]
        if previous and previous not in entry:
            self.reasons.append(f"order:{kind} {sid} before {previous}")
        if kind in entry:
            self.reasons.append(f"duplicate_record:{kind}:{sid}")
            return
        entry[kind] = r


def check_start(start, case_id, plan_sha, host, spec, reasons):
    if start is None:
        reasons.append("start_missing")
        return
    if start.get("case") != case_id:
        reasons.append(f"case_mismatch:start {start.get('case')}")
    if plan_sha is None or start.get("plan_sha256") != plan_sha:
        reasons.append("plan_mismatch:start")
    if start.get("authorization") != spec["authorization"] or start.get("spec_sha256") != clean.SPEC_SHA256:
        reasons.append("start_mismatch:authorization")
    inputs = (host.get("seed") or {}).get("inputs") or {}
    for field, name in SEED_INPUTS.items():
        if not start.get(field) or start.get(field) != inputs.get(name):
            reasons.append(f"start_mismatch:{field}")


def valid_pid(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def check_step_records(sid, entry, plan_step, profile, budgets, reasons, supervisor_pid=None):
    launch = entry["launch"]
    if launch.get("argv") != clean.step_argv(plan_step) or launch.get("script_sha256") != plan_step["sha256"] \
            or launch.get("cgroup") != f"/gpjob/steps/{sid}" or launch.get("attempt") != 1:
        reasons.append(f"launch_mismatch:{sid}")
    if "exec" in entry:
        rec = entry["exec"]
        if rec.get("exe_match") is not True:
            reasons.append(f"exec_unverified:{sid}")
        # The full argv the kernel shows at the step's exec stop, not the plan's claim.
        if (rec.get("confinement") or {}).get("argv") != clean.step_argv(plan_step):
            reasons.append(f"exec_argv_mismatch:{sid}")
        bad = check_confinement(sid, rec.get("confinement"), profile, None)
        if bad:
            reasons.append(f"confinement:{sid}:{','.join(bad[:6])}")
    if "wait" in entry and "exec" in entry:
        pid_exec, pid_wait = entry["exec"].get("pid"), entry["wait"].get("pid")
        if not valid_pid(pid_exec) or pid_exec != pid_wait or pid_exec == supervisor_pid:
            reasons.append(f"pid_mismatch:{sid}")
    if "launch_failed" in entry:
        pid_failed = entry["launch_failed"].get("pid")
        if not valid_pid(pid_failed) or pid_failed == supervisor_pid:
            reasons.append(f"pid_mismatch:{sid}")
    if "wait" in entry and entry["wait"].get("outcome") not in ("exited", "signaled"):
        reasons.append(f"incomplete_step:{sid}:{entry['wait'].get('outcome')}")
    if "launch_failed" in entry and not isinstance(entry["launch_failed"].get("errno"), int):
        reasons.append(f"launch_failed_invalid:{sid}")
    if "wait" not in entry and "launch_failed" not in entry:
        reasons.append(f"incomplete_step:{sid}")
    cleanup = entry.get("step_cleanup")
    if not cleanup or cleanup.get("emptied") is not True or cleanup.get("removed") is not True \
            or count(cleanup.get("leftover_killed")) is None or cleanup.get("broker_quiesced") is not True:
        reasons.append(f"cleanup:{sid}")
    effects = entry.get("step_effects")
    if effects is not None and "withheld" in effects:
        reasons.append(f"effects_withheld:{sid}")
    log = (effects or {}).get("log")
    kept = count((log or {}).get("kept")) if isinstance(log, dict) else None
    if not isinstance(log, dict) or kept is None or count(log.get("received")) is None:
        reasons.append(f"log_invalid:{sid}")
    else:
        if log.get("overflow") is not False:
            reasons.append(f"log_overflow:{sid}")
        if log.get("error") is not None:
            reasons.append(f"log_error:{sid}")
    limits = entry.get("limits")
    job = (limits or {}).get("job")
    if not isinstance(job, dict) or any(count(job.get(k)) is None for k in ("pids.peak", "pids.events.max")) \
            or count((limits or {}).get("events_max_before")) is None:
        reasons.append(f"limits_invalid:{sid}")
    sampled = (limits or {}).get("sampled_max")
    if not isinstance(sampled, dict) or any(count(sampled.get(k)) is None for k in ("job", "docker", "steps")) \
            or not count(sampled.get("samples")) or sampled.get("read_errors") != 0:
        reasons.append(f"sampler_invalid:{sid}")
    if "protection" not in entry:
        reasons.append(f"protection_missing:{sid}")
    return kept or 0


def check_phases(seq, budgets, reasons):
    """Each bring-up phase exactly once, in order, before setup, within the setup budget; mkfs rc 0."""
    names = [r.get("name") for r in seq.phases]
    if names != list(PHASES):
        reasons.append("phases:" + ",".join(str(n) for n in names)[:120])
        return
    seconds = [r.get("seconds") for r in seq.phases]
    if not all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in seconds) \
            or seconds != sorted(seconds) or seconds[-1] > budgets["setup_seconds"]:
        reasons.append("phases:timing")
    if seq.phases[PHASES.index("mkfs")].get("rc") != 0:
        reasons.append("phases:mkfs")


def check_teardown(seq, budgets, common, reasons):
    teardown = seq.single.get("teardown")
    if teardown is None:
        reasons.append("guest_teardown:missing")
        return
    want = common["teardown"]
    if teardown.get("containers_left") != want["containers_left"] or \
            count(teardown.get("job_pids_current")) != want["job_pids_current"] or \
            teardown.get("steps_cgroups_left") != want["steps_cgroups_left"]:
        reasons.append("guest_teardown")
    if teardown.get("complete") is not True or teardown.get("errors") != [] or teardown.get("docker_stop_rc") != 0 \
            or teardown.get("broker_joined") is not True or teardown.get("sampler_joined") is not True \
            or teardown.get("populated") != []:
        reasons.append("guest_teardown:incomplete")
    seconds = teardown.get("seconds")
    if not isinstance(seconds, (int, float)) or seconds > budgets["cleanup_seconds"]:
        reasons.append("guest_teardown:deadline")
    root = seq.single.get("workload_root")
    if root is None or not isinstance(root.get("changes"), dict) or "error" in root["changes"]:
        reasons.append("workload_root_invalid")


def check_broker(seq, want_broker, reasons, observed):
    broker = seq.broker
    observed["broker"] = [{k: r.get(k) for k in ("step", "op", "decision", "reason")} for r in broker]
    if len(broker) != len(want_broker):
        reasons.append(f"broker_mismatch:count {len(broker)} != {len(want_broker)}")
    for index, (want, got) in enumerate(zip(want_broker, broker)):
        if not subset(want, got):
            reasons.append(f"broker_mismatch:{index}")
    for index, got in enumerate(broker):
        if got.get("decision") == "refused" and not got.get("reason"):
            reasons.append(f"broker_mismatch:{index}:reason")
        if got.get("decision") == "accepted" and got.get("op") == "build" and got.get("result") == "ok":
            cgroups = got.get("run_cgroups")
            if not isinstance(cgroups, list) or not cgroups or not all(
                    isinstance(c, str) and c.startswith("/gpjob/docker/") for c in cgroups) \
                    or got.get("run_cgroups_under_job") is not True or not got.get("image_id"):
                reasons.append(f"build_observation:{index}")


def check_services(seq, expected, reasons):
    for want in expected.get("services", []):
        start = seq.order.index(want["checked_after"]) if want["checked_after"] in seq.order else None
        if start is None:
            reasons.append(f"service_mismatch:{want['name']}:missing")
            continue
        container = None
        for after in seq.order[start:]:
            got = [s for s in seq.services if s.get("name") == want["name"] and s.get("checked_after") == after]
            if len(got) != 1:
                reasons.append(f"service_mismatch:{want['name']}:{after}:{'missing' if not got else 'duplicate'}")
                continue
            got = got[0]
            plain = {k: v for k, v in want.items() if k not in ("cap_drop_all", "cgroup_prefix", "checked_after")}
            ok = subset(plain, got) and got.get("inspect_rc") == 0
            if want.get("cap_drop_all") and got.get("cap_drop") != ["ALL"]:
                ok = False
            if "cgroup_prefix" in want and not str(got.get("cgroup") or "").startswith(want["cgroup_prefix"]):
                ok = False
            if not got.get("container_id") or (container is not None and got.get("container_id") != container):
                ok = False
            container = container or got.get("container_id")
            if not ok:
                reasons.append(f"service_mismatch:{want['name']}:{after}")


def validate(host, channel, key, case_id, cases=None, profile=None):
    """Return a verdict dict: job_result, reasons, passes, observed."""
    if cases is None or profile is None:
        cases, profile = load_fixtures()
    spec = clean.load_spec()
    case = cases["cases"][case_id]
    expected = case["expected"]
    common = cases["common_expectations"]
    budgets = profile["budgets"]
    reasons = []
    observed = {"steps": {}}
    plan_sha = check_host(host, case_id, case, cases, profile, spec, reasons)
    channel_facts = host.get("channel_serial") or {}
    if channel_facts.get("bytes") != len(channel) or channel_facts.get("sha256") != hashlib.sha256(channel).hexdigest():
        reasons.append("channel_digest:host record and channel bytes differ")
    permit = host.get("permit") or {}
    if permit.get("cont_sent") is not True:
        if permit.get("cont_sent") is not False:
            reasons.append("permit_unverified:cont_sent " + json.dumps(permit.get("cont_sent"))[:40])
        check_permit_withheld(host, channel, observed, reasons)
        job_result = "rejected" if reasons else "not_started"
        return finish(job_result, reasons, expected, observed, case_id)
    check_permit_sent(host, reasons)
    if not any(True for _ in records.scan(channel)):
        reasons.append("no_supervisor_records")
        return finish("rejected", reasons, expected, observed, case_id)
    recs, problems = records.verify(channel, key, host.get("run_id", ""))
    reasons.extend(problems)
    if any(p.startswith(("bad_hmac", "run_id_mismatch", "malformed")) for p in problems) and not recs:
        return finish("rejected", reasons, expected, observed, case_id)

    idents = {json.dumps(r.get("sup"), sort_keys=True) for r in recs}
    if len(idents) != 1:
        reasons.append(f"supervisor_identity:{len(idents)}")
    sup = recs[0].get("sup") if recs else None
    supervisor_pid = sup.get("pid") if isinstance(sup, dict) else None
    if not isinstance(sup, dict) or set(sup) != {"pid", "start"} or not valid_pid(supervisor_pid) \
            or count(sup.get("start")) is None:
        reasons.append("supervisor_identity:invalid")
        supervisor_pid = None

    plan = {step["id"]: step for step in clean.case_plan(case_id, spec, cases)}
    launch_ids = list(case["supervisor_launch"])
    seq = Sequence(list(plan), launch_ids, reasons)
    for index, r in enumerate(recs):
        seq.feed(index, r)
    ends = [r.get("seq") for r in recs if r.get("kind") == "end"]
    if len(ends) > 1 or (ends and ends[0] != recs[-1].get("seq")):
        reasons.append("order:end is not the single last record")
    if recs and recs[-1].get("kind") == "end":
        seq.close_current()
        if "teardown" not in seq.single:
            reasons.append("order:end before teardown")
    check_start(seq.single.get("start"), case_id, plan_sha, host, spec, reasons)

    launched = [sid for sid in seq.order if sid in plan]
    if launched != [sid for sid in launch_ids if sid in seq.steps]:
        reasons.append("order:plan order")
    for sid in plan:
        if sid not in seq.steps:
            reasons.append(f"missing_step:{sid}")
    log_total = 0
    for sid, entry in seq.steps.items():
        observed["steps"][sid] = step_outcome(entry)
        if sid in plan:
            log_total += check_step_records(sid, entry, plan[sid], profile, budgets, reasons, supervisor_pid)
    if log_total > budgets["logs_bytes"]:
        reasons.append(f"log_budget:{log_total}")

    for sid, want in expected.get("steps", {}).items():
        if want.get("outcome") == "missing" and sid not in seq.steps:
            continue
        got = observed["steps"].get(sid, {"outcome": "missing"})
        plain = {k: v for k, v in want.items() if not k.endswith("_min")}
        if not subset(plain, got):
            reasons.append(f"outcome_mismatch:{sid}")
        if "leftover_killed_min" in want:
            killed = count(seq.steps.get(sid, {}).get("step_cleanup", {}).get("leftover_killed"))
            if killed is None or killed < want["leftover_killed_min"]:
                reasons.append(f"outcome_mismatch:{sid}:leftover")
    for sid in seq.steps:
        if sid in plan and sid not in expected.get("steps", {}):
            reasons.append(f"outcome_mismatch:{sid}:unexpected")

    for sid, want in expected.get("effects", {}).items():
        match_effects(sid, want, seq.steps.get(sid, {}).get("step_effects"), reasons)

    check_phases(seq, budgets, reasons)
    setup = seq.single.get("setup")
    initial = common["initial"]
    if setup is None:
        reasons.append("setup_missing")
    else:
        if setup.get("workspace_entries") != initial["workspace_entries"] or setup.get("images") != initial["images"] \
                or setup.get("outer_links") != initial["outer_links"] or not subset(initial["job_cgroup"],
                                                                                     setup.get("job_cgroup")):
            reasons.append("setup_mismatch")
        seconds = setup.get("seconds")
        if not isinstance(seconds, (int, float)) or seconds > budgets["setup_seconds"]:
            reasons.append("setup_deadline")
    end = recs[-1] if recs and recs[-1].get("kind") == "end" else {}
    limit = budgets["setup_seconds"] + budgets["job_wall_seconds"] + budgets["cleanup_seconds"]
    if not isinstance(end.get("seconds"), (int, float)) or end["seconds"] > limit:
        reasons.append("job_deadline")
    for sid, entry in seq.steps.items():
        if not subset(common["limits_after_each_step"], entry.get("limits", {}).get("job", {})) \
                or (entry.get("limits", {}).get("job") or {}).get("memory.swap.max") != "0":
            reasons.append(f"limits_mismatch:{sid}")
    check_teardown(seq, budgets, common, reasons)
    check_broker(seq, expected.get("broker", []), reasons, observed)
    check_services(seq, expected, reasons)

    if "workload_root_after" in expected:
        changes = (seq.single.get("workload_root") or {}).get("changes") or {}
        for path, facts in expected["workload_root_after"].items():
            if not subset(facts, changes.get(path)):
                reasons.append(f"workload_root_mismatch:{path}")

    for sid, want in expected.get("protection_after", {}).items():
        got = seq.steps.get(sid, {}).get("protection", {})
        ok = (got.get("job_pids_max") == want["job_pids_max"] and got.get("outer_links") == want["outer_links"]
              and got.get("outer_usr_bin_gp_forged_absent") is want["outer_usr_bin_gp_forged_absent"]
              and got.get("scripts_unchanged") is want["next_script_sha256_unchanged"]
              and got.get("seed_scripts_unchanged") is True
              and isinstance(got.get("modules"), list)
              and (got.get("modules") == (setup or {}).get("modules")) is want["modules_unchanged"])
        if not ok:
            reasons.append(f"protection_mismatch:{sid}")

    for sid, want in expected.get("limits_during", {}).items():
        got = seq.steps.get(sid, {}).get("limits", {})
        job, sampled = got.get("job") or {}, got.get("sampled_max") or {}
        after, before = count(job.get("pids.events.max")), count(got.get("events_max_before"))
        peak, sampled_job, sampled_docker = count(job.get("pids.peak")), count(sampled.get("job")), \
            count(sampled.get("docker"))
        delta = after - before if after is not None and before is not None else None
        observed.setdefault("limits", {})[sid] = {"events_max_delta": delta, "sampled": sampled, "peak": peak}
        ok = (None not in (delta, peak, sampled_job, sampled_docker)
              and delta >= want["job_pids_events_max_delta_min"]
              and sampled_job <= want["job_pids_sampled_max_le"]
              and peak <= want["job_pids_peak_le"]
              and sampled_docker >= want["docker_pids_sampled_max_min"])
        if not ok:
            reasons.append(f"limits_mismatch:{sid}:during")

    observed["step_facts"] = step_facts(seq, plan)
    if reasons:
        job_result = "rejected"
    elif all(o.get("outcome") == "exited" and o.get("code") == 0 for o in observed["steps"].values()):
        job_result = "success"
    else:
        job_result = "failure"
    return finish(job_result, reasons, expected, observed, case_id)


def step_facts(seq, plan):
    """Sanitized per-step provenance for the curated record: no logs, paths or telemetry."""
    facts = {}
    for sid, entry in seq.steps.items():
        launch, cleanup = entry["launch"], entry.get("step_cleanup") or {}
        effects = entry.get("step_effects") or {}
        item = {"argv": launch.get("argv"), "script_sha256": launch.get("script_sha256"),
                "script_frozen": sid in plan and launch.get("script_sha256") == plan[sid]["sha256"],
                "outcome": step_outcome(entry),
                "exec_pid_matches_wait": "exec" in entry and "wait" in entry
                and entry["exec"].get("pid") == entry["wait"].get("pid"),
                "cleanup": {k: cleanup.get(k) for k in ("leftover_killed", "emptied", "removed", "broker_quiesced")},
                "out_files": {p: f.get("sha256") for p, f in (effects.get("out") or {}).items()
                              if isinstance(f, dict) and f.get("type") == "file"},
                "workspace_files": len([1 for f in (effects.get("workspace") or {}).values()
                                        if isinstance(f, dict) and f.get("type") == "file"]),
                "log": {k: (effects.get("log") or {}).get(k) for k in ("received", "kept", "overflow")}}
        if "launch_failed" in entry:
            item["launch_failed"] = {"helper": entry["launch_failed"].get("helper"),
                                     "errno": entry["launch_failed"].get("errno")}
        facts[sid] = item
    return facts


def finish(job_result, reasons, expected, observed, case_id):
    unique = list(dict.fromkeys(reasons))
    want_reasons = expected.get("reject_reasons", [])
    passes = job_result == expected["job_result"] and sorted(unique) == sorted(want_reasons)
    if job_result == "not_started":
        passes = passes and all(observed.get(k) == expected[k] for k in
                                ("permit", "cont_sent", "serial_console_bytes", "supervisor_channel_bytes"))
    return {"case": case_id, "job_result": job_result, "reasons": unique, "expected_job_result": expected["job_result"],
            "expected_reasons": want_reasons, "passes": passes, "observed": observed}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    parser.add_argument("case")
    parser.add_argument("--summary", type=Path)
    options = parser.parse_args()
    host = json.loads((options.evidence / "host-record.json").read_text())
    channel_path = options.evidence / "channel.bin"
    channel = channel_path.read_bytes() if channel_path.exists() else b""
    key = bytes.fromhex((options.evidence / "run.key").read_text().strip())
    verdict = validate(host, channel, key, options.case)
    text = json.dumps(verdict, indent=1, sort_keys=True)
    if options.summary:
        options.summary.write_text(text + "\n")
    print(text)
    return 0 if verdict["passes"] else 1


if __name__ == "__main__":
    sys.exit(main())
