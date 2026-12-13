"""Confined prototype evidence validator.

Input: the host record written by host.py, the bytes of the supervisor-only
serial channel, the per-run key, and the frozen fixtures. Output: a verdict
with a job result and the reasons behind it. Workload stdout, workspace
claims and the console serial port are never read.

Every problem becomes a reason with a stable prefix (see
fixture/negative.json). Any reason makes the job result 'rejected'. A case
passes when the job result and the reason set equal the frozen expectation.

  python3 -IB validate.py EVIDENCE_DIR CASE [--summary OUT.json]
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import records  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixture"
TEARDOWN_KEYS = ("qemu_absent", "scope_absent", "domain_absent", "vm_dir_absent", "scratch_absent")
GATE = ("vm_check", "qemu_binary", "qemu_devices", "host_cgroup", "host_parent_io", "vm_state_location",
        "qemu_paused")


def load_fixtures():
    return (json.loads((FIXTURE / "cases.json").read_text()),
            json.loads((FIXTURE / "profile.json").read_text()))


def subset(expected, observed):
    """True when every expected key has an equal value in observed."""
    return isinstance(observed, dict) and all(observed.get(k) == v for k, v in expected.items())


def check_host(host, profile, reasons):
    expect = {k: v for k, v in profile["host_checks"][0]["expect"].items() if k != "slice"}
    cgroup = host.get("checks", {}).get("host_cgroup", {})
    if cgroup.get("values") != expect or not cgroup.get("in_t3build_slice"):
        reasons.append("host_limits:" + json.dumps(cgroup.get("values"), sort_keys=True))
    teardown = host.get("teardown", {})
    missing = [k for k in TEARDOWN_KEYS if teardown.get(k) is not True]
    if missing:
        reasons.append("teardown:" + ",".join(missing))
    permit = host.get("permit", {})
    if permit.get("cont_sent"):
        failed = [c for c in GATE if host.get("checks", {}).get(c, {}).get("pass") is not True]
        before = host.get("checks", {}).get("serial_before_permit")
        if not permit.get("verified") or failed or before != {"console": 0, "channel": 0}:
            reasons.append("permit_unverified:" + ",".join(failed or ["serial_or_flag"]))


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
    if want["cap_eff_equals_cap_bnd"] and facts.get("cap_eff") != facts.get("cap_bnd"):
        bad.append("caps")
    if facts.get("outer_uid") != int(want["uid_map"].split()[1]):
        bad.append("outer_uid")
    if not set(facts.get("dev", ["?"])) <= set(want["dev_entries_allowed"]):
        bad.append("dev")
    roots = [r.replace("<step>", step) for r in want["job_disk_mount_roots_allowed"]]
    for mount in facts.get("mounts", []) or [{}]:
        source, root, point, fstype = (mount.get("source", ""), mount.get("root", ""),
                                       mount.get("point", ""), mount.get("fstype", ""))
        text = " ".join((source, root, point, fstype))
        if source in ("/dev/vda", "/dev/sr0") or fstype == "sysfs" or "docker.sock" in text or "/run/gp-sup" in text \
                or root.startswith("/gp-sup"):
            bad.append("mount:" + point)
        elif source == "/dev/vdb" and not any(root == r or root.startswith(r + "/") for r in roots):
            bad.append("mount_root:" + point)
    if not facts.get("mounts"):
        bad.append("mounts_missing")
    return bad


def match_effects(step, expected, effects, reasons):
    if effects is None:
        reasons.append(f"effect_mismatch:{step}:missing")
        return
    for area in ("workspace", "out"):
        observed = effects.get(area, {})
        for path, facts in expected.get(area, {}).items():
            if not subset(facts, observed.get(path)):
                reasons.append(f"effect_mismatch:{step}:{area}/{path}")
        if area == "out" and expected.get("out_exact"):
            files = {p for p, f in observed.items() if f.get("type") == "file"}
            if files != set(expected.get("out", {})):
                reasons.append(f"effect_mismatch:{step}:out_exact")
    for path in expected.get("workspace_absent", []):
        if path in effects.get("workspace", {}):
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


def validate(host, channel, key, case_id, cases=None, profile=None):
    """Return a verdict dict: job_result, reasons, passes, observed."""
    if cases is None or profile is None:
        cases, profile = load_fixtures()
    case = cases["cases"][case_id]
    expected = case["expected"]
    common = cases["common_expectations"]
    reasons = []
    observed = {"steps": {}}
    check_host(host, profile, reasons)
    permit = host.get("permit", {})
    if not permit.get("cont_sent"):
        observed.update(permit="refused", cont_sent=False,
                        serial_console_bytes=host.get("console_serial", {}).get("bytes"),
                        supervisor_channel_bytes=host.get("channel_serial", {}).get("bytes"))
        if observed["serial_console_bytes"] != 0 or observed["supervisor_channel_bytes"] != 0 or channel:
            reasons.append("permit_unverified:guest_output_without_permit")
        job_result = "rejected" if reasons else "not_started"
        return finish(job_result, reasons, expected, observed, case_id)
    if host.get("channel_serial", {}).get("sha256") != hashlib.sha256(channel).hexdigest() and \
            host.get("channel_serial", {}).get("bytes", 0) <= 4 * 1024 * 1024:
        reasons.append("channel_digest:host record and channel bytes differ")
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

    authorized = [s["id"] for s in case["plan"]]
    steps = {}
    current = None
    setup = None
    by_kind = {}
    for r in recs:
        kind, sid = r.get("kind"), r.get("step")
        by_kind.setdefault(kind, []).append(r)
        if kind == "setup":
            setup = r
        elif kind == "supervisor_error":
            reasons.append("supervisor_error:" + str(r.get("error"))[:80])
        elif kind == "step_launch":
            if sid not in authorized:
                reasons.append(f"unauthorized_step:{sid}")
            if sid in steps:
                reasons.append(f"repeated_launch:{sid}")
                continue
            if current is not None:
                reasons.append(f"order:launch {sid} while {current} active")
            steps[sid] = {"launch": r}
            current = sid
        elif kind in ("step_exec", "step_wait", "step_launch_failed", "step_cleanup", "step_effects",
                      "limits", "protection"):
            entry = steps.get(sid)
            if entry is None:
                reasons.append(f"order:{kind} {sid} before launch")
                continue
            if kind == "step_exec":
                if current != sid or "exec" in entry:
                    reasons.append(f"order:exec {sid}")
                entry["exec"] = r
                if r.get("exe_match") is not True:
                    reasons.append(f"exec_unverified:{sid}")
                bad = check_confinement(sid, r.get("confinement"), profile, None)
                if bad:
                    reasons.append(f"confinement:{sid}:{','.join(bad[:6])}")
            elif kind == "step_wait":
                if "exec" not in entry:
                    reasons.append(f"wait_without_exec:{sid}")
                if current != sid or "wait" in entry:
                    reasons.append(f"order:wait {sid}")
                entry["wait"] = r
                current = None
            elif kind == "step_launch_failed":
                if "exec" in entry or current != sid:
                    reasons.append(f"order:launch_failed {sid}")
                entry["launch_failed"] = r
                current = None
            else:
                if current == sid:
                    reasons.append(f"order:{kind} {sid} before wait")
                entry[kind] = r
    launched_order = [sid for sid in steps if sid in authorized]
    if launched_order != [s for s in authorized if s in steps]:
        reasons.append("order:plan order")
    for sid in authorized:
        if sid not in steps:
            reasons.append(f"missing_step:{sid}")
    for sid, entry in steps.items():
        if "wait" not in entry and "launch_failed" not in entry:
            reasons.append(f"incomplete_step:{sid}")
        observed["steps"][sid] = step_outcome(entry)

    # Frozen per-step outcomes.
    for sid, want in expected.get("steps", {}).items():
        if want.get("outcome") == "missing" and sid not in steps:
            continue
        got = observed["steps"].get(sid, {"outcome": "missing"})
        plain = {k: v for k, v in want.items() if not k.endswith("_min")}
        if not subset(plain, got):
            reasons.append(f"outcome_mismatch:{sid}")
        if "leftover_killed_min" in want:
            killed = steps.get(sid, {}).get("step_cleanup", {}).get("leftover_killed", -1)
            if killed < want["leftover_killed_min"]:
                reasons.append(f"outcome_mismatch:{sid}:leftover")
    for sid in steps:
        if sid in authorized and sid not in expected.get("steps", {}):
            reasons.append(f"outcome_mismatch:{sid}:unexpected")

    for sid, want in expected.get("effects", {}).items():
        match_effects(sid, want, steps.get(sid, {}).get("step_effects"), reasons)

    # Common expectations.
    initial = common["initial"]
    if setup is None:
        reasons.append("setup_missing")
    else:
        if setup.get("workspace_entries") != initial["workspace_entries"] or setup.get("images") != initial["images"] \
                or setup.get("outer_links") != initial["outer_links"] or not subset(initial["job_cgroup"],
                                                                                     setup.get("job_cgroup")):
            reasons.append("setup_mismatch")
    for sid, entry in steps.items():
        limits = entry.get("limits", {}).get("job", {})
        if not subset(common["limits_after_each_step"], limits):
            reasons.append(f"limits_mismatch:{sid}")
    teardown = (by_kind.get("teardown") or [{}])[-1]
    if not subset(common["teardown"], {**teardown, "job_pids_current": _int(teardown.get("job_pids_current"))}):
        reasons.append("guest_teardown")

    broker = [r for r in by_kind.get("broker", [])]
    observed["broker"] = [{k: r.get(k) for k in ("step", "op", "decision", "reason")} for r in broker]
    want_broker = expected.get("broker", [])
    if len(broker) != len(want_broker):
        reasons.append(f"broker_mismatch:count {len(broker)} != {len(want_broker)}")
    for index, (want, got) in enumerate(zip(want_broker, broker)):
        flat = {**got, **{k: v for k, v in (got.get("result") or {}).items()}} if isinstance(got.get("result"), dict) \
            else got
        if not subset(want, flat):
            reasons.append(f"broker_mismatch:{index}")

    services = by_kind.get("service", [])
    for want in expected.get("services", []):
        got = next((s for s in services if s.get("name") == want["name"]
                    and s.get("checked_after") == want["checked_after"]), None)
        if got is None:
            reasons.append(f"service_mismatch:{want['name']}:missing")
            continue
        plain = {k: v for k, v in want.items() if k not in ("cap_drop_all", "cgroup_prefix")}
        ok = subset(plain, got)
        if want.get("cap_drop_all") and got.get("cap_drop") != ["ALL"]:
            ok = False
        if "cgroup_prefix" in want and not str(got.get("cgroup", "")).startswith(want["cgroup_prefix"]):
            ok = False
        if not ok:
            reasons.append(f"service_mismatch:{want['name']}")

    if "workload_root_after" in expected:
        changes = (by_kind.get("workload_root") or [{}])[-1].get("changes", {})
        for path, facts in expected["workload_root_after"].items():
            if not subset(facts, changes.get(path)):
                reasons.append(f"workload_root_mismatch:{path}")

    for sid, want in expected.get("protection_after", {}).items():
        got = steps.get(sid, {}).get("protection", {})
        ok = (got.get("job_pids_max") == want["job_pids_max"] and got.get("outer_links") == want["outer_links"]
              and got.get("outer_usr_bin_gp_forged_absent") is want["outer_usr_bin_gp_forged_absent"]
              and got.get("scripts_unchanged") is want["next_script_sha256_unchanged"]
              and got.get("seed_scripts_unchanged") is True
              and (got.get("modules") == (setup or {}).get("modules")) is want["modules_unchanged"])
        if not ok:
            reasons.append(f"protection_mismatch:{sid}")

    for sid, want in expected.get("limits_during", {}).items():
        got = steps.get(sid, {}).get("limits", {})
        job, sampled = got.get("job", {}), got.get("sampled_max", {})
        delta = _int(job.get("pids.events.max")) - _int(got.get("events_max_before"))
        observed.setdefault("limits", {})[sid] = {"events_max_delta": delta, "sampled": sampled,
                                                  "peak": job.get("pids.peak")}
        ok = (delta >= want["job_pids_events_max_delta_min"]
              and sampled.get("job", 10 ** 9) <= want["job_pids_sampled_max_le"]
              and _int(job.get("pids.peak"), 10 ** 9) <= want["job_pids_peak_le"]
              and sampled.get("docker", -1) >= want["docker_pids_sampled_max_min"])
        if not ok:
            reasons.append(f"limits_mismatch:{sid}:during")

    if reasons:
        job_result = "rejected"
    elif all(o.get("outcome") == "exited" and o.get("code") == 0 for o in observed["steps"].values()):
        job_result = "success"
    else:
        job_result = "failure"
    return finish(job_result, reasons, expected, observed, case_id)


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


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
