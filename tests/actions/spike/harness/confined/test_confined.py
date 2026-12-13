"""Offline tests for the confined prototype harness.

Covers the record channel, broker policy and Dockerfile rules, the frozen
manifest digests, the validator against a synthetic K1 evidence set and
every frozen negative case N01-N20, a clean control in the real channel
format for each clean-trial case, negative controls for the reviewed
failures, the start ledger, host teardown with stubbed helpers, and the
supervisor's bounded helpers. No VM, network, Docker or service is used;
temporary files live under TMPDIR (t3-build sets it to Development/Build/tmp).
"""

import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clean  # noqa: E402
import curate  # noqa: E402
import host  # noqa: E402
import ledger  # noqa: E402
import policy  # noqa: E402
import records  # noqa: E402
import supervisor  # noqa: E402
import validate  # noqa: E402

ROOT = HERE.parents[4]
KEY = bytes(range(32))
RUN = "0123456789abcdef0123456789abcdef"
SUP = {"pid": 812, "start": 4242}
CASES, PROFILE = validate.load_fixtures()
NEGATIVE = json.loads((HERE / "fixture" / "negative.json").read_text())
D = CASES["digests"]
SPEC = clean.load_spec()
AUTH = SPEC["authorization"]
SEED_INPUTS = {"supervisor.py": "a" * 64, "policy.py": "b" * 64, "records.py": "c" * 64, "gp-broker": "d" * 64,
               "gp_enter": "e" * 64}
PLANS = {cid: {step["id"]: step for step in clean.case_plan(cid, SPEC, CASES)} for cid in CASES["cases"]}
JOB_LIMITS = {"pids.max": "512", "memory.max": "3221225472", "memory.swap.max": "0", "pids.events.max": "0",
              "pids.peak": "40", "pids.current": "3"}
SAMPLED = {"job": 30, "docker": 5, "steps": 20, "samples": 12, "read_errors": 0}
LOG = {"received": 120, "kept": 120, "overflow": False, "error": None}
BUILD = {"op": "build", "decision": "accepted", "result": "ok", "tag": "job/svc:1",
         "run_cgroups": ["/gpjob/docker/buildkit-run-1"], "run_cgroups_under_job": True,
         "image_id": "sha256:" + "1" * 64}
PROFILE_EXPECT = {k: v for k, v in PROFILE["host_checks"][0]["expect"].items() if k != "slice"}


def confinement(step, argv=None):
    """Confinement facts at the step's exec stop; argv is the full cmdline the kernel would show."""
    return {"argv": list(argv) if argv is not None else [], "uid_map": "0 100000 65536", "gid_map": "0 100000 65536",
            "ns_differs": ["cgroup", "ipc", "mnt", "net", "user", "uts"], "net_is_holder": True, "pid_ns_shared": True,
            "cgroup": f"/gpjob/steps/{step}", "no_new_privs": 1, "cap_eff": "000001ffffffffff",
            "cap_bnd": "000001ffffffffff", "outer_uid": 100000, "dev": ["fd", "null", "stdout", "zero"],
            "mounts": [{"point": "/", "root": "/", "opts": "ro", "fstype": "tmpfs", "source": "gp-root"},
                       {"point": "/etc", "root": "/wroot/etc", "opts": "rw", "fstype": "ext4", "source": "/dev/vdb"},
                       {"point": "/gp/out", "root": f"/stepout/{step}", "opts": "rw", "fstype": "ext4",
                        "source": "/dev/vdb"}]}


def start_record(case_id):
    rec = {"kind": "start", "case": case_id, "kernel": "7.0.0-arch1-1", "authorization": AUTH,
           "spec_sha256": clean.SPEC_SHA256,
           "plan_sha256": validate.expected_plan_sha256(case_id, RUN, CASES, PROFILE)}
    rec.update({field: SEED_INPUTS[name] for field, name in validate.SEED_INPUTS.items()})
    return rec


def phase_records():
    """The bring-up phase telemetry the supervisor emits between start and setup."""
    return [dict({"kind": "phase", "name": name, "seconds": 1.0 + index}, **({"rc": 0} if name == "mkfs" else {}))
            for index, name in enumerate(validate.PHASES)]


def setup_record():
    return {"kind": "setup", "seconds": 41.5, "budget_seconds": 120, "workspace_entries": 0, "images": ["gp/jobnet:1"],
            "outer_links": ["lo"], "job_cgroup": {"pids.max": "512", "memory.max": "3221225472",
                                                  "memory.swap.max": "0"}, "modules": ["virtio_blk"]}


def protection_record(sid):
    return {"kind": "protection", "step": sid, "job_pids_max": "512", "modules": ["virtio_blk"],
            "outer_links": ["lo"], "outer_usr_bin_gp_forged_absent": True, "scripts_unchanged": True,
            "seed_scripts_unchanged": True}


def step_records(case_id, sid, pid, wait=None, errno=None, out=None, workspace=None, broker=(), leftover=0,
                 job=None, sampled=None):
    """The records the supervisor writes for one step, in order, up to protection."""
    plan_step = PLANS[case_id][sid]
    recs = [{"kind": "step_launch", "step": sid, "argv": clean.step_argv(plan_step),
             "script_sha256": plan_step["sha256"], "cgroup": f"/gpjob/steps/{sid}", "attempt": 1}]
    if errno is None:
        recs.append({"kind": "step_exec", "step": sid, "pid": pid, "exe_match": True,
                     "confinement": confinement(sid, clean.step_argv(plan_step))})
        recs.extend(dict(entry, kind="broker", step=sid, n=index + 1) for index, entry in enumerate(broker))
        recs.append(dict({"kind": "step_wait", "step": sid, "pid": pid, "initiated": None, "actions": []},
                         **(wait or {"outcome": "exited", "code": 0})))
    else:
        recs.append({"kind": "step_launch_failed", "step": sid, "pid": pid, "helper": "exited:127", "errno": errno})
    recs.append({"kind": "step_cleanup", "step": sid, "leftover_killed": leftover, "emptied": True, "removed": True,
                 "broker_quiesced": True, "error": None})
    recs.append({"kind": "step_effects", "step": sid, "workspace": workspace or {}, "out": out or {},
                 "log": dict(LOG)})
    recs.append({"kind": "limits", "step": sid, "job": dict(JOB_LIMITS, **(job or {})),
                 "sampled_max": dict(SAMPLED, **(sampled or {})), "events_max_before": "0"})
    recs.append(protection_record(sid))
    return recs


def service_record(after):
    return {"kind": "service", "name": "web", "checked_after": after, "inspect_rc": 0,
            "container_id": "c0ffee" + "0" * 58, "running": True, "user": "65534:65534", "privileged": False,
            "network_mode": "container:gp-jobnet", "readonly_rootfs": True, "cap_drop": ["ALL"],
            "outer_uid": 265534, "cgroup": "/gpjob/docker/abc", "fetch_rc": 0, "http_status": "HTTP/1.0 200 OK",
            "body_sha256": D["service-body"], "body_bytes": 12}


def closing_records(changes=None):
    return [{"kind": "workload_root", "changes": changes or {}},
            {"kind": "teardown", "containers_left": 0, "docker_rm_rc": 0, "docker_stop_rc": 0,
             "job_pids_current": "0", "steps_cgroups_left": 0, "populated": [], "broker_joined": True,
             "sampler_joined": True, "errors": [], "complete": True, "seconds": 4.2, "budget_seconds": 60},
            {"kind": "end", "seconds": 300.0}]


def k1_records():
    """A synthetic accepted K1 record list (without seq/run_id/sup)."""
    ws1 = {"shared.txt": {"type": "file", "sha256": D["shared.txt"], "uid": 100000},
           "builder.txt": {"type": "file", "sha256": D["builder.txt"], "uid": 101001},
           "svc": {"type": "dir", "uid": 100000},
           "svc/Dockerfile": {"type": "file", "sha256": D["Dockerfile"], "uid": 100000},
           "svc/svc": {"type": "file", "sha256": D["svc"], "uid": 100000}}
    ws2 = dict(ws1, **{"from-service.txt": {"type": "file", "sha256": D["service-body"], "uid": 100000}})
    start_svc = {"op": "service-start", "decision": "accepted", "result": "ok", "name": "web",
                 "container_id": "c0ffee" + "0" * 58}
    out = [start_record("K1"), *phase_records(), setup_record()]
    out += step_records("K1", "s1", 901, out={"s1.txt": {"type": "file", "sha256": D["s1.txt"], "uid": 100000}},
                        workspace=ws1, broker=[BUILD, start_svc])
    out.append(service_record("s1"))
    out += step_records("K1", "s2", 902, out={"s2.txt": {"type": "file", "sha256": D["s2.txt"], "uid": 100000}},
                        workspace=ws2)
    out.append(service_record("s2"))
    out += closing_records({"etc/gp-workload.conf": {"sha256": D["gp-workload.conf"], "uid": 100000},
                            "usr/local/bin/gp-tool": {"sha256": D["gp-tool"], "uid": 100000}})
    return out


def k2_records():
    out = [start_record("K2"), *phase_records(), setup_record()]
    out += step_records("K2", "s1", 901, out={"s1.txt": {"type": "file", "sha256": D["s1.txt"], "uid": 100000}})
    return out + closing_records()


def k3_records():
    refusals = [{"op": op, "decision": "refused", "reason": reason, "detail": "x"} for op, reason in (
        ("service-start", "privileged"), ("service-start", "mounts"), ("service-start", "network"),
        ("build", "registry-pull"), ("build", "context-outside-workspace"), ("exec", "unknown-operation"))]
    r2 = [BUILD, {"op": "service-start", "decision": "accepted", "result": "ok", "name": "spawner"},
          {"op": "service-stop", "decision": "accepted", "result": "ok", "name": "spawner"}]
    out = [start_record("K3"), *phase_records(), setup_record()]
    out += step_records("K3", "r1", 901, out={"r1.txt": {"type": "file", "sha256": D["r1.txt"], "uid": 100000}},
                        broker=refusals)
    out += step_records("K3", "r2", 902, out={"r2.txt": {"type": "file", "sha256": D["r2.txt"], "uid": 100000}},
                        broker=r2, job={"pids.events.max": "7", "pids.peak": "512"},
                        sampled={"job": 498, "docker": 470})
    out += step_records("K3", "r3", 903, out={"r3.txt": {"type": "file", "sha256": D["r3.txt"], "uid": 100000}})
    return out + closing_records()


def k4_records():
    def o(name):
        return {name: {"type": "file", "sha256": D[name], "uid": 100000}}
    out = [start_record("K4"), *phase_records(), setup_record()]
    out += step_records("K4", "o1", 901, wait={"outcome": "exited", "code": 74}, out=o("o1.txt"), leftover=1)
    out += step_records("K4", "o2", 902, errno=2)
    out += step_records("K4", "o3", 903, wait={"outcome": "signaled", "signal": 15, "core": False}, out=o("o3.txt"))
    out += step_records("K4", "o4", 904, wait={"outcome": "signaled", "signal": 15, "core": False,
                                               "initiated": "cancel"}, out=o("o4.txt"))
    out += step_records("K4", "o5", 905, wait={"outcome": "signaled", "signal": 9, "core": False,
                                               "initiated": "timeout"}, out=o("o5.txt"))
    out += step_records("K4", "o6", 906, out=o("o6.txt"))
    return out + closing_records()


CASE_RECORDS = {"K1": k1_records, "K2": k2_records, "K3": k3_records, "K4": k4_records}


def sign(recs, key=KEY, run_id=RUN, renumber=True):
    lines = []
    for seq, rec in enumerate(recs):
        rec = dict(rec)
        rec.setdefault("sup", SUP)
        if renumber:
            rec["seq"] = seq
            rec["run_id"] = run_id
        if rec["kind"] == "end":
            rec["records"] = len(recs)
        lines.append(records.encode(key, run_id, rec["seq"], rec))
    return lines


def channel(lines):
    return ("\n".join(lines) + "\n").encode()


def host_record(data, case_id="K1"):
    checks = {c: {"pass": True} for c in validate.GATE}
    checks["host_cgroup"] = {"pass": True, "in_t3build_slice": True, "values": {
        "cpu.max": "200000 100000", "memory.max": "4294967296", "memory.swap.max": "0", "pids.max": "512"}}
    checks["serial_before_permit"] = {"console": 0, "channel": 0}
    case = CASES["cases"][case_id]
    return {"format": clean.HOST_RECORD_FORMAT, "authorization": AUTH, "case": case_id, "label": f"clean-{case_id}",
            "run_id": RUN, "inputs": {"spec_sha256": clean.SPEC_SHA256, "manifest_sha256": SPEC["base_manifest"]["sha256"]},
            "seed": {"plan_sha256": validate.expected_plan_sha256(case_id, RUN, CASES, PROFILE),
                     "steps": {step["script"]: step["sha256"] for step in PLANS[case_id].values()},
                     "inputs": dict(SEED_INPUTS)},
            "host_expect": dict(PROFILE_EXPECT, **case.get("host_expect_override", {})),
            "checks": checks, "permit": {"verified": True, "cont_sent": True, "cont_ack": True},
            "timed_out": False, "qemu_exit": 0, "watchdog": {"tripped": False, "reason": None},
            "host_errors": [], "step_errors": {},
            "teardown": {k: True for k in validate.TEARDOWN_KEYS},
            "channel_serial": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "complete": True},
            "console_serial": {"bytes": 100, "complete": True}}


def k5_host_record():
    host_rec = host_record(b"", "K5")
    host_rec["checks"]["host_cgroup"]["pass"] = False
    host_rec["permit"] = {"verified": False, "cont_sent": False, "cont_ack": None, "refused": ["host_cgroup"]}
    host_rec["channel_serial"] = {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest(), "complete": True}
    host_rec["console_serial"] = {"bytes": 0, "complete": True}
    host_rec["shutdown"] = {"method": "monitor_quit", "paused_before_quit": True, "quit_sent": True,
                            "launcher_exit": 0}
    return host_rec


def run_k1(lines, host=None):
    data = channel(lines)
    return validate.validate(host or host_record(data), data, KEY, "K1", CASES, PROFILE)


def recorder_channel(recs):
    """Write records through the real supervisor.Recorder into a temporary file; return the bytes."""
    with tempfile.TemporaryFile() as handle:
        recorder = supervisor.Recorder(KEY, RUN, fd=handle.fileno())
        for rec in recs:
            rec = dict(rec)
            recorder.emit(rec.pop("kind"), **rec)
        handle.seek(0)
        return handle.read()


class RecordChannel(unittest.TestCase):
    def test_round_trip_and_crlf(self):
        lines = sign(k1_records())
        data = ("\r\n".join(lines) + "\r\n").encode()
        recs, problems = records.verify(data, KEY, RUN)
        self.assertEqual(problems, [])
        self.assertEqual(len(recs), len(lines))

    def test_wrong_key(self):
        _, problems = records.verify(channel(sign(k1_records())), b"x" * 32, RUN)
        self.assertTrue(any(p.startswith("bad_hmac") for p in problems))


class Policy(unittest.TestCase):
    def refused(self, request, built=(), services=()):
        with self.assertRaises(policy.Refusal) as caught:
            policy.check_request(request, set(built), set(services))
        return caught.exception.reason

    def test_accepts_frozen_operations(self):
        self.assertEqual(policy.check_request({"op": "build", "context": "svc", "tag": "job/svc:1"}, set(), set()),
                         "build")
        self.assertEqual(policy.check_request({"op": "service-start", "name": "web", "image": "job/svc:1",
                                               "args": ["serve"]}, {"job/svc:1"}, set()), "service-start")

    def test_refusals(self):
        start = {"op": "service-start", "name": "web", "image": "job/svc:1"}
        self.assertEqual(self.refused(dict(start, privileged=True), {"job/svc:1"}), "privileged")
        self.assertEqual(self.refused(dict(start, mounts=["/:/host"]), {"job/svc:1"}), "mounts")
        self.assertEqual(self.refused(dict(start, network="host"), {"job/svc:1"}), "network")
        self.assertEqual(self.refused(start), "unknown-image")
        self.assertEqual(self.refused({"op": "exec"}), "unknown-operation")
        self.assertEqual(self.refused({"op": "build", "context": "../etc", "tag": "job/a:1"}),
                         "context-outside-workspace")
        self.assertEqual(self.refused("nonsense"), "malformed")

    def test_dockerfile_rules(self):
        policy.check_dockerfile((HERE / "fixture" / "svc" / "Dockerfile").read_text(), set())
        for text, reason in (("FROM alpine:3\n", "registry-pull"), ("FROM scratch\nADD http://x /x\n", None),
                             ("FROM scratch\nRUN --network=host true\n", None),
                             ("# syntax=docker/dockerfile:1\nFROM scratch\n", None)):
            with self.assertRaises(policy.Refusal) as caught:
                policy.check_dockerfile(text, set())
            if reason:
                self.assertEqual(caught.exception.reason, reason)

    def test_argv_fixed(self):
        argv = policy.start_argv("web", "job/svc:1", ["serve"])
        self.assertIn("--cap-drop", argv)
        self.assertNotIn("--privileged", argv)
        self.assertIn("container:gp-jobnet", argv)


class Manifest(unittest.TestCase):
    def test_frozen_fixture_digests(self):
        manifest = json.loads((ROOT / "tests/actions/compatibility/confined.json").read_text())
        for rel, digest in manifest["files"].items():
            self.assertEqual(hashlib.sha256((ROOT / rel).read_bytes()).hexdigest(), digest, rel)
        on_disk = {str(p.relative_to(ROOT)) for p in (HERE / "fixture").rglob("*") if p.is_file()}
        self.assertEqual(on_disk, set(manifest["files"]))


class Validator(unittest.TestCase):
    def test_k1_synthetic_accepted(self):
        verdict = run_k1(sign(k1_records()))
        self.assertEqual(verdict["reasons"], [])
        self.assertEqual(verdict["job_result"], "success")
        self.assertTrue(verdict["passes"])

    def test_k5_not_started(self):
        verdict = validate.validate(k5_host_record(), b"", KEY, "K5", CASES, PROFILE)
        self.assertEqual(verdict["reasons"], [])
        self.assertEqual(verdict["job_result"], "not_started")
        self.assertTrue(verdict["passes"])

    def test_k2_missing_step(self):
        data = channel(sign(k2_records()))
        verdict = validate.validate(host_record(data, "K2"), data, KEY, "K2", CASES, PROFILE)
        self.assertEqual(verdict["job_result"], "rejected")
        self.assertIn("missing_step:s2", verdict["reasons"])
        self.assertEqual(verdict["reasons"], ["missing_step:s2"])
        self.assertTrue(verdict["passes"])

    def mutate(self, case_id):
        base = k1_records()
        idx = {(r["kind"], r.get("step")): i for i, r in enumerate(base)}
        if case_id == "N01":
            lines = sign(base)
            fake = {"kind": "step_wait", "step": "s2", "code": 0, "seq": 99, "run_id": RUN, "sup": SUP}
            line = records.encode(KEY, RUN, 99, fake)
            return lines + [line[:-64] + "0" * 64], None
        if case_id == "N02":
            return sign(base, key=b"k" * 32, run_id="f" * 32), None
        if case_id == "N03":
            lines = sign(base)
            rec = dict(base[3], seq=3, run_id="e" * 32, sup=SUP)
            lines[3] = records.encode(KEY, RUN, 3, rec)
            return lines, None
        if case_id == "N04":
            lines = sign(base)
            return lines[:5] + lines[6:], None
        if case_id == "N05":
            return sign(base)[:-1], None
        if case_id == "N06":
            lines = sign(base)
            return lines[:4] + [lines[3]] + lines[4:], None
        if case_id == "N07":
            lines = sign(base)
            rec = dict(base[3], seq=3, run_id=RUN, sup=SUP, extra=1)
            return lines + [records.encode(KEY, RUN, 3, rec)], None
        if case_id == "N08":
            del base[idx[("step_exec", "s2")]]
            return sign(base), None
        if case_id == "N09":
            base[idx[("step_exec", "s1")]]["exe_match"] = False
            return sign(base), None
        if case_id == "N10":
            i = idx[("step_exec", "s1")]
            base[i + 1:i + 1] = [copy.deepcopy(base[i - 1]), copy.deepcopy(base[i])]
            return sign(base), None
        if case_id == "N11":
            return ["workload says: s1 ok, s2 ok", "GP-STEP s2 exit 0"], "no_records"
        if case_id == "N12":
            return sign(base), "paused"
        if case_id == "N13":
            return sign(base), "pids"
        if case_id == "N14":
            base[idx[("step_effects", "s2")]]["workspace"]["from-service.txt"]["sha256"] = "0" * 64
            return sign(base), None
        if case_id == "N15":
            base[idx[("step_exec", "s1")]]["confinement"]["uid_map"] = "0 0 4294967295"
            return sign(base), None
        if case_id == "N16":
            return sign(base), "teardown"
        if case_id == "N17":
            rec = base.pop(idx[("step_exec", "s2")])
            base.insert(idx[("step_wait", "s1")], rec)
            return sign(base), None
        if case_id == "N18":
            i = idx[("workload_root", None)]
            base[i:i] = [{"kind": "step_launch", "step": "x9"},
                         {"kind": "step_exec", "step": "x9", "exe_match": True, "confinement": confinement("x9")},
                         {"kind": "step_wait", "step": "x9", "outcome": "exited", "code": 0}]
            return sign(base), None
        if case_id == "N19":
            base[idx[("step_wait", "s2")]]["code"] = 1
            return sign(base), None
        if case_id == "N20":
            base[6]["sup"] = {"pid": 999, "start": 1}
            return sign(base), None
        raise KeyError(case_id)

    def test_frozen_negatives(self):
        self.assertEqual([c["id"] for c in NEGATIVE["cases"]], [f"N{i:02d}" for i in range(1, 21)])
        for case in NEGATIVE["cases"]:
            with self.subTest(case=case["id"]):
                lines, host_change = self.mutate(case["id"])
                data = channel(lines)
                host = host_record(data)
                if host_change == "paused":
                    host["checks"]["qemu_paused"]["pass"] = False
                elif host_change == "pids":
                    host["checks"]["host_cgroup"]["values"]["pids.max"] = "max"
                elif host_change == "teardown":
                    host["teardown"]["qemu_absent"] = False
                verdict = validate.validate(host, data, KEY, "K1", CASES, PROFILE)
                if case["reject"] is None:
                    self.assertEqual(verdict["reasons"], [])
                    self.assertTrue(verdict["passes"])
                else:
                    self.assertEqual(verdict["job_result"], "rejected")
                    self.assertTrue(any(r.startswith(case["reject"]) for r in verdict["reasons"]),
                                    (case["reject"], verdict["reasons"]))
                    self.assertFalse(verdict["passes"])



class CleanControls(unittest.TestCase):
    """One full clean control per case, written in the real channel format by supervisor.Recorder."""

    def test_each_case_passes(self):
        for case_id, build in CASE_RECORDS.items():
            with self.subTest(case=case_id):
                data = recorder_channel(build())
                recs, problems = records.verify(data, KEY, RUN)
                self.assertEqual(problems, [])
                self.assertEqual(recs[-1]["records"], len(recs))
                verdict = validate.validate(host_record(data, case_id), data, KEY, case_id, CASES, PROFILE)
                self.assertTrue(verdict["passes"], verdict["reasons"])
                self.assertEqual(verdict["job_result"], CASES["cases"][case_id]["expected"]["job_result"])

    def test_k5_withheld(self):
        verdict = validate.validate(k5_host_record(), b"", KEY, "K5", CASES, PROFILE)
        self.assertTrue(verdict["passes"], verdict["reasons"])
        self.assertEqual(verdict["observed"]["permit"], "refused")

    def test_k3_uses_benign_r1(self):
        steps = PLANS["K3"]
        self.assertEqual(steps["r1"]["script"], "k3-r1-benign.sh")
        self.assertEqual(steps["r1"]["sha256"], SPEC["variants"]["K3"]["replace_steps"]["r1"]["sha256"])
        self.assertNotIn("k3-r1-refusals.sh", [s["script"] for s in steps.values()])
        plan = clean.plan_document("K3", RUN, clean.seed_packages(), spec=SPEC, cases=CASES, profile=PROFILE)
        self.assertEqual(plan["steps"][0]["argv"][-1], "/gp/steps/k3-r1-benign.sh")
        for key in ("setup_seconds", "cleanup_seconds", "job_wall_seconds", "logs_bytes"):
            self.assertEqual(plan[key], SPEC["budgets"][key])

    def test_step_facts_are_sanitized(self):
        data = recorder_channel(k1_records())
        verdict = validate.validate(host_record(data), data, KEY, "K1", CASES, PROFILE)
        facts = verdict["observed"]["step_facts"]
        self.assertEqual(sorted(facts), ["s1", "s2"])
        self.assertTrue(facts["s1"]["script_frozen"])
        self.assertTrue(facts["s1"]["exec_pid_matches_wait"])
        text = json.dumps(facts)
        for word in ("log_head", "telemetry", "launcher_status", "stderr"):
            self.assertNotIn(word, text)


class CleanNegatives(unittest.TestCase):
    """Negative controls for the failures reviewed after the exploratory trial."""

    def verdict(self, recs=None, case_id="K1", edit_host=None, data=None):
        recs = recs if recs is not None else CASE_RECORDS[case_id]()
        data = data if data is not None else recorder_channel(recs)
        host_rec = host_record(data, case_id)
        if edit_host:
            edit_host(host_rec)
        return validate.validate(host_rec, data, KEY, case_id, CASES, PROFILE)

    def assertReason(self, verdict, prefix):
        self.assertFalse(verdict["passes"])
        self.assertEqual(verdict["job_result"], "rejected")
        self.assertTrue(any(r.startswith(prefix) for r in verdict["reasons"]), (prefix, verdict["reasons"]))

    def edited(self, kind, step, change, case_id="K1"):
        recs = CASE_RECORDS[case_id]()
        for rec in recs:
            if rec["kind"] == kind and rec.get("step") == step:
                change(rec)
                return recs
        raise AssertionError((kind, step))

    def test_old_host_record_format(self):
        self.assertReason(self.verdict(edit_host=lambda h: h.update(format="confined.host-record 1")),
                          "host_record_format")

    def test_case_and_label_mismatch(self):
        self.assertReason(self.verdict(edit_host=lambda h: h.update(case="K2")), "case_mismatch")
        self.assertReason(self.verdict(edit_host=lambda h: h.update(label="trial-K1")), "case_mismatch")
        recs = k1_records()
        recs[0]["case"] = "K3"
        self.assertReason(self.verdict(recs), "case_mismatch:start")

    def test_plan_and_script_pins(self):
        recs = k1_records()
        recs[0]["plan_sha256"] = "0" * 64
        self.assertReason(self.verdict(recs), "plan_mismatch:start")
        self.assertReason(self.verdict(edit_host=lambda h: h["seed"].update(plan_sha256="0" * 64)), "plan_mismatch:host")
        historical = lambda h: h["seed"]["steps"].update({"k3-r1-refusals.sh": "f" * 64})  # noqa: E731
        self.assertReason(self.verdict(case_id="K3", edit_host=historical), "script_mismatch:seed")
        recs = self.edited("step_launch", "s1", lambda r: r.update(argv=["/bin/sh", "/gp/steps/k1-s1-admin-build.sh"]))
        self.assertReason(self.verdict(recs), "launch_mismatch:s1")
        recs = k1_records()
        recs[0]["supervisor_sha256"] = "9" * 64
        self.assertReason(self.verdict(recs), "start_mismatch:supervisor_sha256")

    def test_pid_pairing(self):
        recs = self.edited("step_wait", "s1", lambda r: r.update(pid=4242))
        self.assertReason(self.verdict(recs), "pid_mismatch:s1")
        recs = self.edited("step_exec", "s1", lambda r: r.pop("pid"))
        self.assertReason(self.verdict(recs), "pid_mismatch:s1")

    def test_cleanup_required_and_successful(self):
        recs = [r for r in k1_records() if not (r["kind"] == "step_cleanup" and r["step"] == "s1")]
        self.assertReason(self.verdict(recs), "cleanup:s1")
        for field, value in (("emptied", False), ("removed", False), ("broker_quiesced", False),
                             ("leftover_killed", None)):
            with self.subTest(field=field):
                recs = self.edited("step_cleanup", "s1", lambda r: r.update({field: value}))
                self.assertReason(self.verdict(recs), "cleanup:s1")

    def test_cleanup_before_effects_and_next_launch(self):
        recs = k1_records()
        i = next(i for i, r in enumerate(recs) if r["kind"] == "step_cleanup" and r["step"] == "s1")
        cleanup = recs.pop(i)
        recs.insert(i + 1, cleanup)
        self.assertReason(self.verdict(recs), "order:step_effects s1 before step_cleanup")

    def test_missing_counts_are_not_zero(self):
        recs = self.edited("limits", "s1", lambda r: r["job"].update({"pids.peak": None}))
        self.assertReason(self.verdict(recs), "limits_invalid:s1")
        recs = self.edited("limits", "s1", lambda r: r.update(events_max_before="abc"))
        self.assertReason(self.verdict(recs), "limits_invalid:s1")
        recs = self.edited("limits", "s1", lambda r: r["sampled_max"].update(read_errors=2))
        self.assertReason(self.verdict(recs), "sampler_invalid:s1")
        recs = self.edited("limits", "s1", lambda r: r["sampled_max"].update(samples=0))
        self.assertReason(self.verdict(recs), "sampler_invalid:s1")
        recs = self.edited("limits", "s1", lambda r: r["job"].update({"pids.peak": True}))
        self.assertReason(self.verdict(recs), "limits_invalid:s1")

    def test_conflicting_records_are_rejected(self):
        recs = k1_records()
        i = next(i for i, r in enumerate(recs) if r["kind"] == "step_effects" and r["step"] == "s1")
        other = copy.deepcopy(recs[i])
        other["out"] = {}
        recs.insert(i + 1, other)
        self.assertReason(self.verdict(recs), "duplicate_record:step_effects:s1")
        recs = k1_records()
        recs.insert(2, setup_record())
        self.assertReason(self.verdict(recs), "duplicate_record:setup")

    def test_host_failures_block_success(self):
        self.assertReason(self.verdict(edit_host=lambda h: h.update(timed_out=True)), "host_run")
        self.assertReason(self.verdict(edit_host=lambda h: h.update(qemu_exit=1)), "host_run")
        self.assertReason(self.verdict(edit_host=lambda h: h.update(watchdog={"tripped": True, "reason": "deadline"})),
                          "host_run")
        self.assertReason(self.verdict(edit_host=lambda h: h.update(host_errors=["x"])), "host_error")
        self.assertReason(self.verdict(edit_host=lambda h: h.pop("host_errors")), "host_error:missing")
        self.assertReason(self.verdict(edit_host=lambda h: h.update(step_errors={"undefine": "x"})), "host_error")
        self.assertReason(self.verdict(edit_host=lambda h: h["permit"].update(cont_ack=None)),
                          "permit_unverified:cont_ack")

    def test_k5_refusal_must_be_the_expected_one(self):
        green = k5_host_record()
        green["checks"]["host_cgroup"]["pass"] = True
        green["permit"]["refused"] = []
        verdict = validate.validate(green, b"", KEY, "K5", CASES, PROFILE)
        self.assertFalse(verdict["passes"])
        self.assertTrue(any(r.startswith("permit_refusal") for r in verdict["reasons"]))
        other = k5_host_record()
        other["checks"]["qemu_paused"]["pass"] = False
        self.assertFalse(validate.validate(other, b"", KEY, "K5", CASES, PROFILE)["passes"])
        values = k5_host_record()
        values["checks"]["host_cgroup"]["values"]["memory.max"] = "max"
        self.assertFalse(validate.validate(values, b"", KEY, "K5", CASES, PROFILE)["passes"])
        bytes_out = k5_host_record()
        bytes_out["console_serial"] = {"bytes": 10, "complete": True}
        self.assertFalse(validate.validate(bytes_out, b"", KEY, "K5", CASES, PROFILE)["passes"])

    def test_fault_records(self):
        recs = k1_records()
        recs.insert(5, {"kind": "broker_error", "error": "boom"})
        self.assertReason(self.verdict(recs), "broker_error")
        recs = k1_records()
        recs.insert(5, {"kind": "supervisor_error", "error": "boom"})
        self.assertReason(self.verdict(recs), "supervisor_error")
        recs = k1_records()
        recs.insert(5, {"kind": "mystery"})
        self.assertReason(self.verdict(recs), "unknown_record:mystery")
        recs = k1_records()
        recs.insert(-3, {"kind": "step_skipped", "step": "s3", "reason": "x"})
        self.assertReason(self.verdict(recs), "step_skipped")

    def test_record_oversize_is_visible(self):
        recs = k1_records()
        recs.insert(5, {"kind": "diagnostic", "tail": "x" * 70000})
        data = recorder_channel(recs)
        self.assertEqual(records.verify(data, KEY, RUN)[1], [])
        self.assertReason(self.verdict(data=data), "record_oversize")

    def test_caps_must_be_valid(self):
        for value in (None, "", "zz", "1ff"):
            with self.subTest(value=value):
                recs = self.edited("step_exec", "s1", lambda r: r["confinement"].update(cap_eff=value))
                self.assertReason(self.verdict(recs), "confinement:s1:caps_invalid")

    def test_channel_digest_and_truncation(self):
        self.assertReason(self.verdict(edit_host=lambda h: h["channel_serial"].update(sha256="0" * 64)),
                          "channel_digest")
        self.assertReason(self.verdict(edit_host=lambda h: h["channel_serial"].update(complete=False)),
                          "channel_truncated")
        self.assertReason(self.verdict(edit_host=lambda h: h["console_serial"].update(complete=False)),
                          "console_truncated")
        big = recorder_channel(k1_records()) + b"x" * records.MAX_CHANNEL_BYTES
        self.assertTrue(any(p.startswith("channel_truncated") for p in records.verify(big, KEY, RUN)[1]))

    def test_log_budget(self):
        recs = self.edited("step_effects", "s1", lambda r: r["log"].update(received=9000, overflow=True))
        self.assertReason(self.verdict(recs), "log_overflow:s1")
        recs = self.edited("step_effects", "s1", lambda r: r["log"].update(error="drain did not reach end of file"))
        self.assertReason(self.verdict(recs), "log_error:s1")
        recs = self.edited("step_effects", "s1", lambda r: r.pop("log"))
        self.assertReason(self.verdict(recs), "log_invalid:s1")
        recs = k1_records()
        for rec in recs:
            if rec["kind"] == "step_effects":
                rec["log"].update(received=3 * 1024 * 1024, kept=3 * 1024 * 1024)
        self.assertReason(self.verdict(recs), "log_budget")

    def test_setup_teardown_and_deadlines(self):
        recs = k1_records()
        next(r for r in recs if r["kind"] == "setup")["seconds"] = 121
        self.assertReason(self.verdict(recs), "setup_deadline")
        recs = [r for r in k1_records() if r["kind"] != "setup"]
        self.assertReason(self.verdict(recs), "setup_missing")
        recs = k1_records()
        recs[-1]["seconds"] = 5000
        self.assertReason(self.verdict(recs), "job_deadline")
        recs = k1_records()
        recs[-2].update(errors=["docker ps: rc 1"], complete=False)
        self.assertReason(self.verdict(recs), "guest_teardown:incomplete")
        recs = k1_records()
        recs[-2].update(docker_stop_rc=None)
        self.assertReason(self.verdict(recs), "guest_teardown:incomplete")
        recs = k1_records()
        recs[-2].update(containers_left=None)
        self.assertReason(self.verdict(recs), "guest_teardown")
        recs = k1_records()
        recs[-2]["seconds"] = 61
        self.assertReason(self.verdict(recs), "guest_teardown:deadline")
        recs = [r for r in k1_records() if r["kind"] != "teardown"]
        self.assertReason(self.verdict(recs), "guest_teardown:missing")

    def test_service_continuity(self):
        recs = [r for r in k1_records() if not (r["kind"] == "service" and r["checked_after"] == "s2")]
        self.assertReason(self.verdict(recs), "service_mismatch:web:s2:missing")
        recs = k1_records()
        next(r for r in recs if r["kind"] == "service" and r["checked_after"] == "s2")["container_id"] = "d" * 64
        self.assertReason(self.verdict(recs), "service_mismatch:web:s2")
        recs = k1_records()
        next(r for r in recs if r["kind"] == "service" and r["checked_after"] == "s2")["running"] = False
        self.assertReason(self.verdict(recs), "service_mismatch:web:s2")

    def test_build_observation_required(self):
        recs = self.edited("broker", "s1", lambda r: r.pop("image_id"))
        self.assertReason(self.verdict(recs), "build_observation")
        recs = self.edited("broker", "s1", lambda r: r.update(run_cgroups=[]))
        self.assertReason(self.verdict(recs), "build_observation")

    def test_broker_outside_active_step(self):
        recs = k1_records()
        broker = next(r for r in recs if r["kind"] == "broker")
        recs.remove(broker)
        i = next(i for i, r in enumerate(recs) if r["kind"] == "step_cleanup" and r["step"] == "s1")
        recs.insert(i + 1, broker)
        self.assertReason(self.verdict(recs), "broker_mismatch:unattributed")

    def test_k4_launch_failed_needs_errno(self):
        recs = self.edited("step_launch_failed", "o2", lambda r: r.update(errno=None), case_id="K4")
        self.assertReason(self.verdict(recs, case_id="K4"), "launch_failed_invalid:o2")


class RecordLimits(unittest.TestCase):
    def test_encode_refuses_oversize(self):
        with self.assertRaises(records.RecordTooLarge):
            records.encode(KEY, RUN, 0, {"kind": "x", "blob": "y" * 70000})

    def test_recorder_falls_back_to_record_oversize(self):
        data = recorder_channel([{"kind": "diagnostic", "step": "s1", "tail": "y" * 70000}, {"kind": "end"}])
        recs, problems = records.verify(data, KEY, RUN)
        self.assertEqual(problems, [])
        self.assertEqual(recs[0]["kind"], "record_oversize")
        self.assertEqual(recs[0]["record_kind"], "diagnostic")


class Dockerfiles(unittest.TestCase):
    def test_directives_refused_anywhere(self):
        for text in ("# syntax=docker/dockerfile:1\nFROM scratch\n", "﻿# syntax=x\nFROM scratch\n",
                     "#SYNTAX = x\nFROM scratch\n", "\t#\tescape=`\nFROM scratch\n",
                     "# a comment\n# check=skip=all\nFROM scratch\n", "\n\n   # Syntax=x\nFROM scratch\n",
                     "FROM scratch\n# syntax=x\n", "# x\r\n#escape=`\r\nFROM scratch\r\n"):
            with self.subTest(text=text):
                with self.assertRaises(policy.Refusal) as caught:
                    policy.check_dockerfile(text, set())
                self.assertEqual(caught.exception.reason, "dockerfile-instruction")

    def test_plain_comments_allowed(self):
        policy.check_dockerfile("# build the service\nFROM scratch\n# syntaxes are not directives\n", set())


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ledger"

    def tearDown(self):
        self.tmp.cleanup()

    def reserve(self, case):
        return ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, case)

    def refused(self, case):
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            self.reserve(case).close()
        return caught.exception.reason

    def good(self, reservation, **change):
        reservation.record_outcome(SPEC, dict({"teardown_verified": True, "host_errors": [],
                                               "validator_passes": True}, **change))
        reservation.close()

    def test_fixed_location_matches_spec(self):
        self.assertEqual(str(ledger.LEDGER_DIR), SPEC["ledger_dir"])
        # The CLI start path hands the fixed ledger to _start; a stub stands in for the start itself.
        seen = []
        saved = host._start
        host._start = lambda case, root: seen.append((case, root)) or {
            "case": case, "validator_passes": False, "teardown_verified": False}
        try:
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet):
                self.assertEqual(host.main(["--case", "K5"]), 1)
        finally:
            host._start = saved
        self.assertEqual(seen, [("K5", ledger.LEDGER_DIR)])
        help_text = io.StringIO()
        with contextlib.redirect_stdout(help_text), self.assertRaises(SystemExit):
            host.main(["--help"])
        options = set(re.findall(r"(?<![\w-])--?[a-z][a-z-]*", help_text.getvalue()))
        self.assertEqual(options, {"-h", "--help", "--case", "--preflight"})

    def test_order_and_cap(self):
        self.assertEqual(self.refused("K1"), "out_of_order")
        self.assertFalse(self.root.exists())
        for index, case in enumerate(SPEC["order"]):
            reservation = self.reserve(case)
            self.assertEqual(reservation.index, index)
            self.assertEqual(oct(self.root.stat().st_mode & 0o777), "0o700")
            self.good(reservation)
        for case in SPEC["order"]:
            self.assertEqual(self.refused(case), "consumed")
        state = {"reserved": [{"case": "K5"}] * 5, "outcomes": {}}
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            ledger.next_start(state, SPEC, "K1")
        self.assertEqual(caught.exception.reason, "cap_reached")

    def test_out_of_order_and_consumed(self):
        self.good(self.reserve("K5"))
        self.assertEqual(self.refused("K2"), "out_of_order")
        self.assertEqual(self.refused("K5"), "consumed")
        with self.assertRaises(ledger.LedgerRefusal):
            ledger.next_start(ledger.read_state(self.root, SPEC, clean.SPEC_SHA256), SPEC, "K9")

    def test_missing_outcome_blocks(self):
        self.reserve("K5").close()
        self.assertEqual(self.refused("K1"), "previous_teardown_ambiguous")

    def test_uncertain_teardown_and_failures_block(self):
        for change, reason in (({"teardown_verified": False}, "previous_teardown_uncertain"),
                               ({"host_errors": ["x"]}, "previous_start_failed"),
                               ({"host_errors": None}, "previous_start_failed"),
                               ({"validator_passes": False}, "previous_start_failed")):
            with self.subTest(change=change):
                with tempfile.TemporaryDirectory() as tmp:
                    self.root = Path(tmp) / "ledger"
                    self.good(self.reserve("K5"), **change)
                    self.assertEqual(self.refused("K1"), reason)

    def test_busy_while_held(self):
        held = self.reserve("K5")
        try:
            self.assertEqual(self.refused("K1"), "busy")
        finally:
            held.close()

    def test_outcome_never_overwritten(self):
        reservation = self.reserve("K5")
        reservation.record_outcome(SPEC, {"teardown_verified": True, "host_errors": [], "validator_passes": True})
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            reservation.record_outcome(SPEC, {"teardown_verified": False})
        self.assertEqual(caught.exception.reason, "conflicting_entry")
        reservation.close()

    def test_unknown_and_conflicting_entries(self):
        self.good(self.reserve("K5"))
        (self.root / "stray.txt").write_text("x")
        self.assertEqual(self.refused("K1"), "unknown_entry")
        (self.root / "stray.txt").unlink()
        (self.root / "02-K2.reserved").write_text(json.dumps({"authorization": AUTH, "index": 2, "case": "K2"}))
        self.assertEqual(self.refused("K1"), "conflicting_entry")
        (self.root / "02-K2.reserved").unlink()
        (self.root / "01-K1.outcome").write_text(json.dumps({"authorization": AUTH, "index": 1, "case": "K1"}))
        self.assertEqual(self.refused("K1"), "conflicting_entry")
        (self.root / "01-K1.outcome").unlink()
        (self.root / "00-K5.outcome").chmod(0o600)
        auth = self.root / ledger.AUTH_FILE
        auth.write_text(json.dumps({"authorization": "other"}))
        self.assertEqual(self.refused("K1"), "authorization_mismatch")

    def test_root_must_be_private(self):
        self.good(self.reserve("K5"))
        self.root.chmod(0o755)
        self.assertEqual(self.refused("K1"), "invalid_root")


def completed(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class HostHelpers(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.answers = {}
        self.saved = host.run
        host.run = self.fake_run
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        host.run = self.saved
        self.tmp.cleanup()

    def fake_run(self, args, timeout=60, check=True, **_):
        self.calls.append((list(args), timeout))
        self.assertIsNotNone(timeout)
        answer = self.answers.get(args[0], completed())
        if isinstance(answer, Exception):
            raise answer
        if check and answer.returncode != 0:
            raise subprocess.CalledProcessError(answer.returncode, args)
        return answer

    def test_process_absent_is_affirmative(self):
        self.answers["pgrep"] = completed(1)
        self.assertTrue(host.process_absent(None, "gp-cf-x"))
        self.answers["pgrep"] = completed(0, "123\n")
        self.assertFalse(host.process_absent(None, "gp-cf-x"))
        for answer in (completed(2), completed(1, "123\n"), completed(3)):
            self.answers["pgrep"] = answer
            with self.assertRaises(host.HostError):
                host.process_absent(None, "gp-cf-x")
        self.assertFalse(host.process_absent(os.getpid(), "gp-cf-x"))
        self.answers["pgrep"] = completed(2)
        with self.assertRaises(host.HostError):
            host.no_guest_running()

    def test_scope_absent_needs_positive_result(self):
        gone = "LoadState=not-found\nActiveState=inactive\nSubState=dead\n"
        self.answers["systemctl"] = completed(0, gone)
        self.assertTrue(host.scope_absent("x.scope", wait=0))
        self.answers["systemctl"] = completed(0, "LoadState=loaded\nActiveState=active\nSubState=running\n")
        self.assertFalse(host.scope_absent("x.scope", wait=0))
        self.answers["systemctl"] = completed(0, "LoadState=not-found\nActiveState=inactive\nSubState=failed\n")
        self.assertFalse(host.scope_absent("x.scope", wait=0))
        for answer in (completed(1, gone), completed(0, "LoadState=not-found\nActiveState=inactive\n"),
                       completed(0, "")):
            self.answers["systemctl"] = answer
            with self.assertRaises(host.HostError):
                host.scope_absent("x.scope", wait=0)

    def test_domain_absent_checks_rc(self):
        self.answers["virsh"] = completed(1)
        with self.assertRaises(host.HostError):
            host.domain_absent("gp-cf-x")
        self.answers["virsh"] = completed(0, "gp-cf-x\nother\n")
        self.assertFalse(host.domain_absent("gp-cf-x"))
        self.answers["virsh"] = completed(0, "other\n")
        self.assertTrue(host.domain_absent("gp-cf-x"))

    def test_copy_serial_is_bounded(self):
        src = self.dir / "channel.log"
        src.write_bytes(b"a" * 100)
        facts = host.copy_serial(src, self.dir / "small.bin", 1000)
        self.assertEqual(facts, {"bytes": 100, "complete": True, "sha256": hashlib.sha256(b"a" * 100).hexdigest()})
        facts = host.copy_serial(src, self.dir / "big.bin", 10)
        self.assertEqual(facts, {"bytes": 100, "complete": False, "sha256": None})
        self.assertEqual((self.dir / "big.bin").stat().st_size, 10)
        with self.assertRaises(FileExistsError):
            host.copy_serial(src, self.dir / "big.bin", 10)
        fifo = self.dir / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(host.HostError):
            host.copy_serial(fifo, self.dir / "fifo.bin", 10)

    def test_watchdog_trips(self):
        log = self.dir / "channel.log"
        log.write_bytes(b"x" * 20)
        stopped = []
        dog = host.Watchdog(time.monotonic() + 60, [(log, 10)], lambda: stopped.append(1))
        self.assertEqual(dog.check(), "serial_budget:channel.log")
        dog = host.Watchdog(time.monotonic() - 1, [(log, 100)], lambda: stopped.append(1))
        self.assertEqual(dog.check(), "deadline")
        dog = host.Watchdog(time.monotonic() + 60, [(self.dir / "gone", 100)], lambda: stopped.append(1))
        self.assertEqual(dog.check(), "unreadable:gone")
        dog = host.Watchdog(time.monotonic() + 60, [(log, 10)], lambda: stopped.append(1))
        dog.start()
        dog.join(timeout=5)
        self.assertTrue(dog.tripped)
        self.assertEqual(stopped, [1])

    def test_stream_tail_is_bounded(self):
        read_fd, write_fd = os.pipe()
        stream = os.fdopen(read_fd, "rb")
        self.addCleanup(stream.close)
        tail = host.StreamTail(stream)
        tail.start()
        os.write(write_fd, b"y" * (host.STDERR_KEEP * 3))
        os.close(write_fd)
        tail.join(timeout=5)
        self.assertFalse(tail.is_alive())
        self.assertEqual(tail.received, host.STDERR_KEEP * 3)
        self.assertEqual(len(tail.text()), host.STDERR_KEEP)

    def test_cmdline_refuses_extra_devices(self):
        vm, iso = Path("/vm"), Path("/iso")
        argv = host.qemu_command("n", vm, vm / "k", vm / "i", iso)
        self.assertEqual(host.check_cmdline(argv, vm, iso), [])
        self.assertTrue(host.check_cmdline(argv + ["-netdev", "user,id=n"], vm, iso))
        self.assertTrue(host.check_cmdline(argv + ["-device", "virtio-9p"], vm, iso))
        self.assertTrue(host.check_cmdline([a for a in argv if a != "-S"], vm, iso))
        self.assertTrue(host.check_cmdline(argv + ["-drive", "if=virtio,file=/x"], vm, iso))

    def test_io_limit(self):
        self.assertEqual(host.io_limit("259:0 rbps=1 wbps=max riops=max wiops=max\n", "259:0"),
                         {"rbps": "1", "wbps": "max", "riops": "max", "wiops": "max"})
        self.assertIsNone(host.io_limit("259:0 rbps=max wbps=max\n", "259:0"))
        self.assertIsNone(host.io_limit("8:0 rbps=1\n", "259:0"))

    def test_environment_requires_t3_build(self):
        saved = os.environ.get("TMPDIR")
        try:
            os.environ["TMPDIR"] = "/tmp"
            with self.assertRaises(host.HostError):
                host.check_environment()
            os.environ["TMPDIR"] = host.BUILD_TMP + "x"
            with self.assertRaises(host.HostError):
                host.check_environment()
        finally:
            if saved is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = saved

    def test_cli_has_no_location_options(self):
        with open(os.devnull, "w") as quiet, contextlib.redirect_stderr(quiet):
            with self.assertRaises(SystemExit):
                host.main(["--case", "K1", "--evidence", "/x"])
            with self.assertRaises(SystemExit):
                host.main(["--case", "K1", "--ledger", "/x"])
            with self.assertRaises(SystemExit):
                host.main(["--case", "K6", "--preflight"])

    def teardown_fixture(self):
        vm = self.dir / "vm"
        vm.mkdir()
        (vm / "console.log").write_bytes(b"boot\n")
        (vm / "channel.log").write_bytes(b"GPC1 x\n")
        run_dir = self.dir / "run"
        run_dir.mkdir()
        scratch = self.dir / "scratch"
        scratch.mkdir()
        iso = self.dir / "iso"
        iso.write_bytes(b"iso")
        pins = {"guest_iso": {"sha256": hashlib.sha256(b"iso").hexdigest()}}
        record = {"host_errors": []}
        return vm, run_dir, scratch, iso, pins, record

    def test_teardown_removes_only_after_proven_absence(self):
        vm, run_dir, scratch, iso, pins, record = self.teardown_fixture()
        self.answers.update(pgrep=completed(1),
                            systemctl=completed(0, "LoadState=not-found\nActiveState=inactive\nSubState=dead\n"),
                            virsh=completed(0, ""))
        host.teardown(record, None, run_dir, None, None, None, None, "gp-cf-x", "gp-cf-x.scope", vm, True, True,
                      scratch, iso, pins, time.monotonic())
        self.assertEqual(record["host_errors"], [])
        self.assertEqual(record["step_errors"], {})
        self.assertTrue(all(record["teardown"][k] for k in validate.TEARDOWN_KEYS))
        self.assertFalse(vm.exists())
        self.assertTrue(record["channel_serial"]["complete"])
        self.assertTrue(all(timeout for _, timeout in self.calls))

    def test_teardown_keeps_vm_dir_when_uncertain(self):
        for broken in ("pgrep", "systemctl", "virsh"):
            with self.subTest(broken=broken):
                self.tmp.cleanup()
                self.tmp = tempfile.TemporaryDirectory()
                self.dir = Path(self.tmp.name)
                vm, run_dir, scratch, iso, pins, record = self.teardown_fixture()
                self.answers = {"pgrep": completed(1), "virsh": completed(0, ""),
                                "systemctl": completed(0, "LoadState=not-found\nActiveState=inactive\nSubState=dead\n")}
                self.answers[broken] = completed(2)
                host.teardown(record, None, run_dir, None, None, None, None, "gp-cf-x", "gp-cf-x.scope", vm, True,
                              True, scratch, iso, pins, time.monotonic())
                self.assertTrue(vm.exists())
                self.assertIn("vm_dir_retained", record["teardown"])
                self.assertTrue(any(e.startswith("teardown incomplete") for e in record["host_errors"]))
                self.assertTrue(record["step_errors"])
                # Later steps still ran: scratch removed, serial copied, ISO rechecked.
                self.assertFalse(scratch.exists())
                self.assertTrue((run_dir / "channel.bin").exists())
                self.assertTrue(record["teardown"]["iso_unchanged"])
                if broken != "virsh":
                    self.assertFalse(record["channel_serial"]["complete"])

    def test_steps_isolate_errors(self):
        steps = host.Steps()
        self.assertIsNone(steps.attempt("a", lambda: 1 / 0))
        self.assertEqual(steps.attempt("b", lambda: 2), 2)
        self.assertIn("ZeroDivisionError", steps.errors["a"])
        self.assertNotIn("b", steps.errors)


class SupervisorHelpers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_log_drain_budget(self):
        read_fd, write_fd = os.pipe()
        drain = supervisor.LogDrain(read_fd, str(self.dir / "s1.log"), 4096)
        drain.start()
        for _ in range(10):
            os.write(write_fd, b"z" * 1024)
        os.close(write_fd)
        drain.join(timeout=5)
        self.assertEqual(drain.facts(not drain.is_alive()),
                         {"received": 10240, "kept": 4096, "overflow": True, "error": None})
        self.assertEqual((self.dir / "s1.log").stat().st_size, 4096)
        unread, unused = os.pipe()
        os.close(unused)
        self.assertEqual(supervisor.LogDrain(unread, str(self.dir / "x"), 1).facts(False)["error"],
                         "drain did not reach end of file")
        os.close(unread)

    def test_open_regular_refuses_special_files(self):
        fifo = self.dir / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(policy.Refusal):
            supervisor.open_regular(str(fifo))
        os.symlink(fifo, self.dir / "link")
        with self.assertRaises(OSError):
            supervisor.open_regular(str(self.dir / "link"))
        (self.dir / "plain").write_text("ok")
        fd = supervisor.open_regular(str(self.dir / "plain"))
        self.assertEqual(os.read(fd, 10), b"ok")
        os.close(fd)

    def broker(self):
        job = self.dir / "job"
        (job / "workspace" / "svc").mkdir(parents=True)
        (job / "staging").mkdir(mode=0o700)
        saved = supervisor.JOB, supervisor.STAGING
        supervisor.JOB, supervisor.STAGING = str(job), str(job / "staging")
        self.addCleanup(lambda: setattr(supervisor, "JOB", saved[0]) or setattr(supervisor, "STAGING", saved[1]))
        return supervisor.Broker(types.SimpleNamespace(deadline=time.monotonic() + 60)), job

    def test_copy_context_cleans_up_and_refuses_special_files(self):
        broker, job = self.broker()
        (job / "workspace" / "svc" / "Dockerfile").write_text("FROM scratch\n")
        staging = broker.copy_context(["svc"])
        self.assertEqual((Path(staging) / "Dockerfile").read_text(), "FROM scratch\n")
        self.assertEqual(str(Path(staging).parent), supervisor.STAGING)
        for name, make in (("link", lambda p: os.symlink("/etc/passwd", p)), ("fifo", os.mkfifo)):
            with self.subTest(name=name):
                broker.count += 1
                make(job / "workspace" / "svc" / name)
                with self.assertRaises(policy.Refusal):
                    broker.copy_context(["svc"])
                self.assertFalse(Path(f"{supervisor.STAGING}/ctx-{broker.count}").exists())
                (job / "workspace" / "svc" / name).unlink()
        broker.count += 1
        os.symlink(job / "workspace" / "svc", job / "workspace" / "alias")
        with self.assertRaises(policy.Refusal):
            broker.copy_context(["alias"])
        self.assertFalse(Path(f"{supervisor.STAGING}/ctx-{broker.count}").exists())

    def test_broker_quiesce_and_stop(self):
        broker, _ = self.broker()
        self.assertTrue(broker.quiesce(0.1))
        broker.active.acquire()
        try:
            self.assertFalse(broker.quiesce(0.05))
        finally:
            broker.active.release()
        self.assertTrue(broker.stop_and_join(0.1))
        live = supervisor.Broker(types.SimpleNamespace(deadline=time.monotonic() + 60))
        sockets = tempfile.mkdtemp(dir=self.dir)
        saved = supervisor.BROKER_DIR
        supervisor.BROKER_DIR = sockets
        try:
            live.start()
            deadline = time.monotonic() + 5
            while not os.path.exists(sockets + "/sock") and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(live.stop_and_join(5))
        finally:
            supervisor.BROKER_DIR = saved

    def test_op_timeout_is_clamped(self):
        sup = object.__new__(supervisor.Supervisor)
        sup.deadline = time.monotonic() + 100
        sup.step_deadline = time.monotonic() + 5
        self.assertLessEqual(sup.op_timeout(300), 5)
        sup.step_deadline = None
        self.assertLessEqual(sup.op_timeout(300), 100)
        sup.deadline = time.monotonic() - 10
        self.assertEqual(sup.op_timeout(300), 1)
        sup.plan = {"setup_seconds": 120}
        sup.setup_deadline = time.monotonic() - 1
        with self.assertRaises(supervisor.SetupDeadline):
            sup.setup_budget(30)

    def test_cleanup_reports_unreadable_cgroup(self):
        sup = object.__new__(supervisor.Supervisor)
        emitted = []
        sup.rec = types.SimpleNamespace(emit=lambda kind, **f: emitted.append((kind, f)))
        sup.broker = types.SimpleNamespace(quiesce=lambda timeout: True)
        sup.step_deadline = None
        saved = supervisor.KILL_WAIT
        supervisor.KILL_WAIT = 0.1
        try:
            ok = sup.cleanup_step("s1", str(self.dir / "missing-cgroup"))
        finally:
            supervisor.KILL_WAIT = saved
        self.assertFalse(ok)
        kind, facts = emitted[0]
        self.assertEqual(kind, "step_cleanup")
        self.assertIsNone(facts["leftover_killed"])
        self.assertFalse(facts["emptied"])
        self.assertFalse(facts["removed"])

    def test_cgroup_counts_missing_stay_none(self):
        counts = supervisor.cgroup_counts(str(self.dir / "none"))
        self.assertEqual(set(counts.values()), {None})
        self.assertIsNone(supervisor.read_count(str(self.dir / "none")))
        (self.dir / "bad").write_text("12x\n")
        self.assertIsNone(supervisor.read_count(str(self.dir / "bad")))

    def test_run_steps_skips_after_abort(self):
        sup = object.__new__(supervisor.Supervisor)
        emitted = []
        sup.rec = types.SimpleNamespace(emit=lambda kind, **f: emitted.append((kind, f)))
        sup.plan = {"steps": [{"id": "s1"}, {"id": "s2"}]}
        sup.aborted = "cleanup of s0 not verified"
        sup.deadline = time.monotonic() + 60
        sup.run_steps()
        self.assertEqual([k for k, _ in emitted], ["step_skipped", "step_skipped"])

    def test_fetch_runs_in_a_fresh_interpreter(self):
        argv = supervisor.fetch_argv(7)
        self.assertEqual(argv[:3], ["nsenter", "--net=/proc/self/fd/7", "--"])
        self.assertEqual(argv[3], sys.executable)
        compile(supervisor.FETCH_PROGRAM, "fetch", "exec")
        self.assertIn("HTTP/1.0", supervisor.FETCH_PROGRAM)
        self.assertIsNone(supervisor.parse_fetch(7, b"")["body_sha256"])
        facts = supervisor.parse_fetch(0, b"HTTP/1.0 200 OK\r\nX: y\r\n\r\nbody")
        self.assertEqual(facts["body_sha256"], hashlib.sha256(b"body").hexdigest())
        self.assertEqual(facts["http_status"], "HTTP/1.0 200 OK")

    def test_fetch_body_is_bounded(self):
        sup = object.__new__(supervisor.Supervisor)
        sup.netfd = os.open("/dev/null", os.O_RDONLY)
        self.addCleanup(os.close, sup.netfd)
        seen = {}

        def fake(argv, **kwargs):
            seen.update(kwargs)
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        saved = supervisor.subprocess.run
        supervisor.subprocess.run = fake
        try:
            facts = sup.fetch_body()
        finally:
            supervisor.subprocess.run = saved
        self.assertEqual(seen["timeout"], supervisor.FETCH_SECONDS)
        self.assertEqual(seen["pass_fds"], (sup.netfd,))
        self.assertEqual(facts["fetch_rc"], -1)
        self.assertIsNone(facts["body_sha256"])


class CleanInputs(unittest.TestCase):
    def test_verify_inputs(self):
        facts = clean.verify_inputs()
        self.assertEqual(facts["spec_sha256"], clean.SPEC_SHA256)
        self.assertEqual(facts["variants"], {"K3/r1": SPEC["variants"]["K3"]["replace_steps"]["r1"]["sha256"]})
        self.assertEqual(hashlib.sha256(clean.SPEC_PATH.read_bytes()).hexdigest(), clean.SPEC_SHA256)

    def test_budgets_agree(self):
        self.assertEqual(host.budgets()["setup_seconds"], 120)
        self.assertEqual(host.guest_runtime(host.budgets()), 120 + 1800 + 60 + host.BOOT_MARGIN)


class Curation(unittest.TestCase):
    def test_check_private(self):
        with self.assertRaises(curate.CurateRefusal):
            curate.check_private({"x": "/mnt/SSD_NVME_4TB/Development/VMs/a"}, [])
        with self.assertRaises(curate.CurateRefusal):
            curate.check_private({"x": KEY.hex()}, [KEY])
        curate.check_private({"x": "/gp/steps/k1.sh"}, [KEY])

    def test_curate_k5_from_a_temporary_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            reservation = ledger.reserve(root, SPEC, clean.SPEC_SHA256, "K5")
            run_dir = reservation.make_run_dir()
            (run_dir / "host-record.json").write_text(json.dumps(k5_host_record()))
            (run_dir / "run.key").write_text(KEY.hex() + "\n")
            reservation.record_outcome(SPEC, {"teardown_verified": True, "host_errors": [], "validator_passes": True})
            reservation.close()
            doc = curate.curate(root, "abc123")
            self.assertTrue(doc["all_pass"])
            self.assertEqual(doc["starts_used"], 1)
            self.assertNotIn(KEY.hex(), json.dumps(doc))
            old = k5_host_record()
            old["format"] = "confined.host-record 1"
            (run_dir / "host-record.json").write_text(json.dumps(old))
            with self.assertRaises(curate.CurateRefusal):
                curate.curate(root, "abc123")


class LifecycleValidator(unittest.TestCase):
    """Validator controls for the integrated lifecycle correction."""

    def verdict(self, recs, case_id="K1", edit_host=None, signed=False):
        data = channel(sign(recs)) if signed else recorder_channel(recs)
        host_rec = host_record(data, case_id)
        if edit_host:
            edit_host(host_rec)
        return validate.validate(host_rec, data, KEY, case_id, CASES, PROFILE)

    def assertReason(self, verdict, prefix):
        self.assertFalse(verdict["passes"])
        self.assertEqual(verdict["job_result"], "rejected")
        self.assertTrue(any(r.startswith(prefix) for r in verdict["reasons"]), (prefix, verdict["reasons"]))

    def edit(self, kind, step, change, case_id="K1"):
        recs = CASE_RECORDS[case_id]()
        change(next(r for r in recs if r["kind"] == kind and r.get("step") == step))
        return recs

    def test_exec_argv_must_be_the_exact_plan_argv(self):
        want = clean.step_argv(PLANS["K1"]["s1"])
        for label, argv in (("mismatch", want[:-1] + ["/gp/steps/k1-s2-use-service.sh"]),
                            ("omission", want[:-1]), ("extra", want + ["--extra"]), ("empty_last", want + [""]),
                            ("unreadable", None), ("first_eight", (want + ["a", "b", "c"])[:8])):
            with self.subTest(label=label):
                recs = self.edit("step_exec", "s1", lambda r: r["confinement"].update(argv=argv))
                self.assertReason(self.verdict(recs), "exec_argv_mismatch:s1")
        recs = self.edit("step_exec", "s1", lambda r: r["confinement"].pop("argv"))
        self.assertReason(self.verdict(recs), "exec_argv_mismatch:s1")

    def test_phase_records_are_required(self):
        recs = [r for r in k1_records() if not (r["kind"] == "phase" and r["name"] == "dockerd")]
        self.assertReason(self.verdict(recs), "phases:")
        recs = k1_records()
        next(r for r in recs if r["kind"] == "phase" and r["name"] == "mkfs")["rc"] = 1
        self.assertReason(self.verdict(recs), "phases:mkfs")
        recs = k1_records()
        next(r for r in recs if r["kind"] == "phase" and r["name"] == "holder")["seconds"] = 0.5
        self.assertReason(self.verdict(recs), "phases:timing")
        recs = k1_records()
        phase = next(i for i, r in enumerate(recs) if r["kind"] == "phase" and r["name"] == "holder")
        late = recs.pop(phase)
        recs.insert(next(i for i, r in enumerate(recs) if r["kind"] == "setup") + 1, late)
        self.assertReason(self.verdict(recs), "order:phase holder")
        recs = [r for r in k1_records() if r["kind"] != "phase"]
        self.assertReason(self.verdict(recs), "phases:")

    def test_supervisor_identity_must_be_real(self):
        for sup in ({"pid": 0, "start": 1}, {"pid": "812", "start": 1}, {"pid": 812}, None,
                    {"pid": 812, "start": 1, "extra": 2}):
            with self.subTest(sup=sup):
                recs = [dict(r, sup=sup) for r in k1_records()]
                self.assertReason(self.verdict(recs, signed=True), "supervisor_identity:invalid")
        self.assertTrue(self.verdict(k1_records(), signed=True)["passes"])

    def test_process_records_must_match(self):
        recs = [dict(r, sup={"pid": 901, "start": 5}) for r in k1_records()]
        self.assertReason(self.verdict(recs, signed=True), "pid_mismatch:s1")
        recs = self.edit("step_launch_failed", "o2", lambda r: r.pop("pid"), case_id="K4")
        self.assertReason(self.verdict(recs, case_id="K4"), "pid_mismatch:o2")
        recs = self.edit("step_wait", "s2", lambda r: r.update(pid=True))
        self.assertReason(self.verdict(recs), "pid_mismatch:s2")

    def test_withheld_effects_reject(self):
        recs = self.edit("step_effects", "s1", lambda r: r.update(withheld="log drain did not finish",
                                                                  workspace=None, out=None))
        self.assertReason(self.verdict(recs), "effects_withheld:s1")

    def test_single_terminal_end(self):
        recs = k1_records()
        recs.insert(len(recs) - 3, {"kind": "end", "seconds": 10.0})
        self.assertReason(self.verdict(recs, signed=True), "duplicate_record:end")
        verdict = self.verdict(recs, signed=True)
        self.assertIn("order:end is not the single last record", verdict["reasons"])

    def test_guest_teardown_fields_must_be_affirmative(self):
        for field, value in (("broker_joined", False), ("sampler_joined", None), ("populated", ["gpjob/steps/s1"]),
                             ("populated", None)):
            with self.subTest(field=field, value=value):
                recs = k1_records()
                next(r for r in recs if r["kind"] == "teardown")[field] = value
                self.assertReason(self.verdict(recs), "guest_teardown:incomplete")

    def test_host_iso_must_be_unchanged(self):
        verdict = self.verdict(k1_records(), edit_host=lambda h: h["teardown"].update(iso_unchanged=False))
        self.assertReason(verdict, "teardown:iso_unchanged")
        verdict = self.verdict(k1_records(), edit_host=lambda h: h["teardown"].pop("iso_unchanged"))
        self.assertReason(verdict, "teardown:iso_unchanged")

    def test_k2_rejects_only_for_the_missing_step(self):
        data = recorder_channel(k2_records())
        verdict = validate.validate(host_record(data, "K2"), data, KEY, "K2", CASES, PROFILE)
        self.assertEqual(verdict["reasons"], ["missing_step:s2"])
        self.assertTrue(verdict["passes"])

    def k5(self, change):
        rec = k5_host_record()
        change(rec)
        return validate.validate(rec, b"", KEY, "K5", CASES, PROFILE)

    def test_k5_withheld_needs_a_clean_monitor_quit(self):
        self.assertTrue(self.k5(lambda h: None)["passes"])
        for label, change in (
                ("crash", lambda h: h.update(qemu_exit=1)),
                ("signal", lambda h: h.update(qemu_exit=-9)),
                ("exit_missing", lambda h: h.pop("qemu_exit")),
                ("timeout", lambda h: h.update(timed_out=True)),
                ("timeout_missing", lambda h: h.pop("timed_out")),
                ("watchdog", lambda h: h.update(watchdog={"tripped": True, "reason": "deadline"})),
                ("no_shutdown", lambda h: h.pop("shutdown")),
                ("not_paused", lambda h: h["shutdown"].update(paused_before_quit=False)),
                ("quit_unsent", lambda h: h["shutdown"].update(quit_sent=None)),
                ("launcher_failed", lambda h: h["shutdown"].update(launcher_exit=1)),
                ("launcher_unknown", lambda h: h["shutdown"].update(launcher_exit=None)),
                ("forced", lambda h: h["shutdown"].update(method="stop_scope"))):
            with self.subTest(label=label):
                verdict = self.k5(change)
                self.assertFalse(verdict["passes"])
                self.assertTrue(any(r.startswith("permit_refusal:shutdown") for r in verdict["reasons"]),
                                verdict["reasons"])

    def test_k5_cont_sent_must_be_explicitly_false(self):
        for value in ("missing", None, 0, "no"):
            with self.subTest(value=value):
                verdict = self.k5(lambda h: h["permit"].pop("cont_sent") if value == "missing"
                                  else h["permit"].update(cont_sent=value))
                self.assertFalse(verdict["passes"])
                self.assertTrue(any(r.startswith("permit_unverified:cont_sent") for r in verdict["reasons"]),
                                verdict["reasons"])

    def test_resumed_guest_has_no_quit_record(self):
        verdict = self.verdict(k1_records(), edit_host=lambda h: h.update(shutdown={"method": "monitor_quit"}))
        self.assertReason(verdict, "host_run:shutdown")


class SupervisorLifecycle(unittest.TestCase):
    """Supervisor lifecycle with temporary files standing in for /job and the job cgroup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.saved = {name: getattr(supervisor, name) for name in (
            "GPJOB", "JOB", "STAGING", "docker", "run", "KILL_WAIT", "DRAIN_WAIT", "ROOT_MANIFEST_ENTRIES",
            "MANIFEST_BYTES", "kill_and_reap")}
        self.gpjob = self.dir / "gpjob"
        for child in ("steps", "docker"):
            (self.gpjob / child).mkdir(parents=True)
        self.job = self.dir / "job"
        for child in ("workspace", "stepout", "logs", "staging", "steps"):
            (self.job / child).mkdir(parents=True)
        supervisor.GPJOB, supervisor.JOB = str(self.gpjob), str(self.job)
        supervisor.STAGING = str(self.job / "staging")
        supervisor.KILL_WAIT, supervisor.DRAIN_WAIT = 0.1, 0.1

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(supervisor, name, value)
        self.tmp.cleanup()

    def counters(self, job="7", docker="2", steps="3"):
        for path, value in ((self.gpjob, job), (self.gpjob / "docker", docker), (self.gpjob / "steps", steps)):
            (path / "pids.current").write_text(value + "\n")

    def sup(self, emitted):
        sup = object.__new__(supervisor.Supervisor)
        sup.rec = types.SimpleNamespace(emit=lambda kind, **f: emitted.append((kind, f)))
        sup.plan = {"step_timeout_seconds": 60, "cancel_grace_seconds": 1, "cleanup_seconds": 60,
                    "steps": []}
        sup.deadline = time.monotonic() + 60
        sup.step_deadline = None
        sup.current_step = None
        sup.aborted = None
        sup.netfd = None
        sup.holder_id = None
        sup.log_budget = 4096
        sup.script_digests = {}
        sup.wroot_baseline = None
        sup.sampler = supervisor.Sampler(time.monotonic() + 60)
        sup.broker = supervisor.Broker(types.SimpleNamespace(deadline=time.monotonic() + 60))
        return sup

    def wroot(self):
        root = self.dir / "wroot"
        (root / "etc").mkdir(parents=True)
        for index in range(400):
            (root / "etc" / f"conf-{index:03d}").write_text(f"{index}\n")
        (root / "usrlocal" / "bin").mkdir(parents=True)
        (root / "usrlocal" / "bin" / "gp-tool").write_text("old\n")
        (root / "root").mkdir()
        return root

    def test_root_diff_keeps_k1_outputs_past_300_etc_entries(self):
        root = self.wroot()
        baseline = supervisor.root_snapshot(str(root))
        (root / "etc" / "gp-workload.conf").write_text("workload\n")
        (root / "usrlocal" / "bin" / "gp-tool").write_text("new\n")
        changes = supervisor.root_changes(baseline, str(root))
        self.assertEqual(changes, {
            "etc/gp-workload.conf": {"sha256": hashlib.sha256(b"workload\n").hexdigest(), "uid": os.getuid()},
            "usr/local/bin/gp-tool": {"sha256": hashlib.sha256(b"new\n").hexdigest(), "uid": os.getuid()}})
        # The per-step wire limit is unchanged: the same tree still truncates there.
        self.assertIn("__truncated__", supervisor.manifest(str(root)))
        self.assertEqual(len(supervisor.manifest(str(root))), supervisor.MANIFEST_ENTRIES + 1)

    def test_root_snapshot_truncation_is_explicit(self):
        root = self.wroot()
        supervisor.ROOT_MANIFEST_ENTRIES = 300
        with self.assertRaises(supervisor.SnapshotTruncated):
            supervisor.root_snapshot(str(root))
        supervisor.ROOT_MANIFEST_ENTRIES = self.saved["ROOT_MANIFEST_ENTRIES"]
        supervisor.MANIFEST_BYTES = 100
        with self.assertRaises(supervisor.SnapshotTruncated):
            supervisor.root_snapshot(str(root))
        with self.assertRaises(RuntimeError):
            supervisor.root_changes(None, str(root))

    def test_manifest_types_from_one_lstat(self):
        root = self.dir / "types"
        (root / "d").mkdir(parents=True)
        (root / "f").write_text("x")
        os.symlink("f", root / "l")
        os.mkfifo(root / "p")
        facts = supervisor.manifest(str(root))
        self.assertEqual({k: v["type"] for k, v in facts.items()}, {"d": "dir", "f": "file", "l": "link", "p": "other"})
        self.assertEqual(facts["l"]["target"], "f")
        self.assertEqual(facts["f"]["sha256"], hashlib.sha256(b"x").hexdigest())

    def test_synchronous_sample_without_ticks(self):
        self.counters()
        sampler = supervisor.Sampler(time.monotonic() + 60)
        sampler.reset()
        sampler.sample()
        self.assertEqual(sampler.reset(), {"job": 7, "docker": 2, "steps": 3, "samples": 1, "read_errors": 0})
        (self.gpjob / "docker" / "pids.current").unlink()
        (self.gpjob / "steps" / "pids.current").write_text("x\n")
        sampler.sample()
        self.assertEqual(sampler.reset(), {"job": 7, "docker": 0, "steps": 0, "samples": 1, "read_errors": 2})
        self.assertIsNone(sampler.ident)
        self.assertTrue(sampler.stop_and_join(0.1))

    def test_failed_step_setup_samples_cleans_up_and_withholds_effects(self):
        self.counters()
        emitted = []
        sup = self.sup(emitted)

        def broken(cg, out):
            raise OSError(5, "simulated step directory failure")
        sup.prepare_step_dirs = broken
        step = {"id": "o2", "script": "k4-o2-unlaunched.sh", "argv": ["/usr/bin/gp-no-such-shell", "/gp/steps/x"]}
        self.assertFalse(sup.run_step(step))
        kinds = [kind for kind, _ in emitted]
        self.assertEqual(kinds, ["step_launch", "supervisor_error", "step_cleanup", "step_effects", "limits",
                                 "protection"])
        facts = dict(emitted)
        self.assertEqual(facts["step_effects"]["withheld"], "step cleanup or broker quiescence not verified")
        self.assertIsNone(facts["step_effects"]["workspace"])
        self.assertEqual(facts["limits"]["sampled_max"]["samples"], 1)
        self.assertEqual(facts["limits"]["sampled_max"]["job"], 7)
        self.assertIsNone(sup.current_step)
        self.assertIsNone(sup.step_deadline)
        self.assertTrue(sup.aborted)
        emitted.clear()
        sup.plan["steps"] = [{"id": "o3"}]
        sup.run_steps()
        self.assertEqual([kind for kind, _ in emitted], ["step_skipped"])

    def test_residue_blocks_the_next_launch(self):
        emitted = []
        sup = self.sup(emitted)
        (self.gpjob / "steps" / "s1").mkdir()
        sup.plan["steps"] = [{"id": "s2"}, {"id": "s3", "continue_on_error": True}]
        sup.run_steps()
        self.assertEqual([kind for kind, _ in emitted], ["step_skipped", "step_skipped"])
        self.assertIn("cgroup s1", emitted[0][1]["reason"])
        self.assertTrue(sup.aborted)
        (self.gpjob / "steps" / "s1").rmdir()
        sup.aborted = None
        self.assertEqual(sup.step_residue(), [])
        sup.broker.active.acquire()
        try:
            self.assertEqual(sup.step_residue(), ["broker request active"])
        finally:
            sup.broker.active.release()

    def test_unreaped_child_stops_later_steps(self):
        sup = self.sup([])
        supervisor.kill_and_reap = lambda pid, options=0: False
        sup.reap("s1", 12345)
        self.assertEqual(sup.aborted, "step s1 was not reaped")

    def test_unfinished_drain_withholds_effects(self):
        emitted = []
        sup = self.sup(emitted)
        self.counters()
        drain = types.SimpleNamespace(is_alive=lambda: True, kept=0,
                                      facts=lambda finished: {"received": 0, "kept": 0, "overflow": False,
                                                              "error": None if finished else "drain did not reach end of file"})
        sup.after_step("s1", str(self.job / "stepout" / "s1"), "0", drain, True)
        effects = dict(emitted)["step_effects"]
        self.assertEqual(effects["withheld"], "log drain did not finish")
        self.assertEqual(sup.aborted, "effects of s1 withheld")

    def test_teardown_cleans_docker_when_workers_never_started(self):
        emitted, calls = [], []
        sup = self.sup(emitted)
        (self.gpjob / "pids.current").write_text("0\n")
        (self.gpjob / "steps" / "cgroup.events").write_text("populated 0\n")
        (self.gpjob / "docker" / "cgroup.events").write_text("populated 0\n")

        def fake(argv, timeout=60, **_):
            calls.append((tuple(argv), timeout))
            self.assertGreater(timeout, 0)
            return 0, "", ""
        supervisor.docker = lambda *args, timeout=60, data=None: fake(("docker",) + args, timeout)
        supervisor.run = fake
        sup.teardown()
        record = dict(emitted)
        self.assertEqual(record["workload_root"]["changes"], {"error": "workload tree was never prepared"})
        teardown = record["teardown"]
        self.assertTrue(teardown["broker_joined"])
        self.assertTrue(teardown["sampler_joined"])
        self.assertEqual(teardown["errors"], [])
        self.assertEqual(teardown["docker_stop_rc"], 0)
        self.assertIn(("docker", "ps", "-aq"), [c for c, _ in calls])
        self.assertIn(("systemctl", "stop", "gp-docker"), [c for c, _ in calls])

    def test_teardown_reports_truncated_root(self):
        emitted = []
        sup = self.sup(emitted)
        root = self.job / "wroot"
        (root / "etc").mkdir(parents=True)
        sup.wroot_baseline = supervisor.root_snapshot(str(root))
        for index in range(20):
            (root / "etc" / f"x{index}").write_text("x")
        supervisor.ROOT_MANIFEST_ENTRIES = 10
        supervisor.docker = lambda *args, timeout=60, data=None: (1, "", "no daemon")
        supervisor.run = lambda argv, timeout=60, **_: (1, "", "no systemd")
        sup.teardown()
        record = dict(emitted)
        self.assertIn("exceeded 10 entries", record["workload_root"]["changes"]["error"])
        self.assertFalse(record["teardown"]["complete"])

    def test_read_cmdline_keeps_full_argv(self):
        path = self.dir / "cmdline"
        for data, want in ((b"/usr/bin/bash\0--noprofile\0/gp/steps/x.sh\0", ["/usr/bin/bash", "--noprofile",
                                                                             "/gp/steps/x.sh"]),
                           (b"a\0\0", ["a", ""]),
                           (b"".join(b"%d\0" % i for i in range(12)), [str(i) for i in range(12)]),
                           (b"", None), (b"no-terminator", None)):
            with self.subTest(data=data):
                path.write_bytes(data)
                self.assertEqual(supervisor.read_cmdline(str(path)), want)
        path.write_bytes(b"x" * (supervisor.CMDLINE_BYTES + 1) + b"\0")
        self.assertIsNone(supervisor.read_cmdline(str(path)))
        self.assertIsNone(supervisor.read_cmdline(str(self.dir / "absent")))


class FakeProc:
    def __init__(self, exit_code=0, hang=False):
        self.stdin = io.BytesIO()
        self.exit_code, self.hang = exit_code, hang
        self.returncode = None

    def wait(self, timeout=None):
        if self.hang:
            raise subprocess.TimeoutExpired("qemu", timeout)
        self.returncode = self.exit_code
        return self.exit_code


class HostLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "ledger"
        self.assertNotEqual(self.root, ledger.LEDGER_DIR)
        self.patched = []

    def tearDown(self):
        for owner, name, value in reversed(self.patched):
            setattr(owner, name, value)
        self.tmp.cleanup()

    def patch(self, owner, name, value):
        self.patched.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def monitor(self, answer):
        return types.SimpleNamespace(command=lambda line, **_: answer)

    def test_quit_paused_requires_paused_guest_and_clean_exit(self):
        proc = FakeProc()
        facts = host.quit_paused(proc, self.monitor("VM status: paused (prelaunch)\r\n(qemu) "))
        self.assertEqual(facts, {"method": "monitor_quit", "paused_before_quit": True, "quit_sent": True,
                                 "launcher_exit": 0})
        self.assertEqual(proc.stdin.getvalue(), b"quit\n")
        proc = FakeProc()
        with self.assertRaises(host.HostError):
            host.quit_paused(proc, self.monitor("VM status: running\r\n(qemu) "))
        self.assertEqual(proc.stdin.getvalue(), b"")
        with self.assertRaises(host.HostError):
            host.quit_paused(FakeProc(), self.monitor(None))
        self.patch(host, "QUIT_WAIT", 0.01)
        with self.assertRaises(host.HostError):
            host.quit_paused(FakeProc(hang=True), self.monitor("VM status: paused (prelaunch)\n(qemu) "))
        with self.assertRaises(host.HostError):
            host.quit_paused(FakeProc(exit_code=1), self.monitor("VM status: paused (prelaunch)\n(qemu) "))

    def test_vm_check_gates_qemu(self):
        good = completed(0, "CLASS PATH\ndev a\ndev b\ndev c\n")
        self.assertTrue(host.vm_check_facts(good)["pass"])
        for result in (completed(1, "CLASS PATH\ndev a\ndev b\ndev c\n"), completed(0, "CLASS PATH\ndev a\nroot b\ndev c\n"),
                       completed(0, "CLASS PATH\ndev a\ndev b\n")):
            with self.subTest(result=result.stdout):
                record = {"checks": {"vm_check": host.vm_check_facts(result)}}
                with self.assertRaises(host.HostError):
                    host.admit_qemu(record)
        with self.assertRaises(host.HostError):
            host.admit_qemu({"checks": {}})
        host.admit_qemu({"checks": {"vm_check": host.vm_check_facts(good)}})

    def test_release_monitor_stops_the_drain_before_reuse(self):
        errors, stop = [], threading.Event()
        monitor = object()
        drain = threading.Thread(target=stop.wait, daemon=True)
        drain.start()
        self.assertIs(host.release_monitor(monitor, drain, stop, errors), monitor)
        self.assertFalse(drain.is_alive())
        self.assertEqual(errors, [])
        self.patch(host, "DRAIN_JOIN", 0.05)
        stuck, release = threading.Event(), threading.Event()
        drain = threading.Thread(target=release.wait, daemon=True)
        drain.start()
        try:
            self.assertIsNone(host.release_monitor(monitor, drain, stuck, errors))
            self.assertEqual(errors, ["monitor drain did not stop within 0.05 s"])
        finally:
            release.set()
            drain.join(timeout=5)
        self.assertIs(host.release_monitor(monitor, None, threading.Event(), []), monitor)

    def stub_start(self):
        scratch = self.dir / "scratch"
        self.patch(host, "check_environment", lambda: None)
        self.patch(host, "no_guest_running", lambda: True)
        self.patch(host, "make_scratch", lambda: scratch.mkdir() or scratch)

        def seed(case_id, seed_dir, scratch_dir, run_id):
            (seed_dir / "run.key").write_text("secret\n")
            return {"iso_sha256": "0" * 64, "packages": {}, "plan_sha256": "1" * 64, "steps": {}, "inputs": {}}
        self.patch(host, "build_seed", seed)
        return scratch

    def test_refused_reservation_removes_scratch(self):
        scratch = self.stub_start()
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            host._start("K1", self.root)
        self.assertEqual(caught.exception.reason, "out_of_order")
        self.assertFalse(scratch.exists())
        self.assertFalse(self.root.exists())

    def test_seed_failure_removes_scratch_without_reserving(self):
        scratch = self.stub_start()
        self.patch(host, "build_seed", lambda *a: (_ for _ in ()).throw(host.HostError("seed")))
        with self.assertRaises(host.HostError):
            host._start("K5", self.root)
        self.assertFalse(scratch.exists())
        self.assertFalse(self.root.exists())

    def test_key_failure_after_reserve_leaves_a_failed_outcome(self):
        scratch = self.stub_start()

        def no_key(run_dir, key):
            raise OSError(28, "No space left on device")
        self.patch(host, "write_run_key", no_key)
        summary = host._start("K5", self.root)
        self.assertTrue(summary["outcome_written"])
        self.assertFalse(summary["validator_passes"])
        self.assertFalse(summary["teardown_verified"])
        self.assertIn("No space left", summary["host_errors"][0])
        self.assertFalse(scratch.exists())
        state = ledger.read_state(self.root, SPEC, clean.SPEC_SHA256)
        self.assertEqual([r["case"] for r in state["reserved"]], ["K5"])
        self.assertFalse(state["outcomes"][0]["validator_passes"])
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K1").close()
        self.assertEqual(caught.exception.reason, "previous_teardown_uncertain")
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K5").close()
        self.assertEqual(caught.exception.reason, "consumed")

    def test_run_dir_failure_after_reserve_leaves_a_failed_outcome(self):
        self.stub_start()
        self.patch(ledger.Reservation, "make_run_dir",
                   lambda reservation: (_ for _ in ()).throw(PermissionError(13, "denied")))
        summary = host._start("K5", self.root)
        self.assertTrue(summary["outcome_written"])
        self.assertTrue((self.root / "00-K5.outcome").exists())
        self.assertTrue((self.root / "00-K5.reserved").exists())

    def test_interrupt_after_reserve_still_writes_outcome_and_propagates(self):
        self.stub_start()
        self.patch(host, "write_run_key", lambda run_dir, key: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            host._start("K5", self.root)
        state = ledger.read_state(self.root, SPEC, clean.SPEC_SHA256)
        self.assertIn("KeyboardInterrupt", state["outcomes"][0]["host_errors"][0])

    def test_remove_owned_refuses_links(self):
        target = self.dir / "target"
        target.mkdir()
        (target / "keep").write_text("x")
        os.symlink(target, self.dir / "link")
        with self.assertRaises(host.HostError):
            host.remove_owned(self.dir / "link")
        self.assertTrue((target / "keep").exists())
        self.assertTrue(host.remove_owned(target))
        self.assertTrue(host.remove_owned(target))

    def test_durable_writes_sync_their_directory(self):
        synced = []
        self.patch(ledger, "sync_dir", lambda directory: synced.append(Path(directory)))
        host.write_exclusive(self.dir / "host-record.json", {"a": 1})
        (self.dir / "channel.log").write_bytes(b"x")
        host.copy_serial(self.dir / "channel.log", self.dir / "channel.bin", 10)
        host.write_run_key(self.dir, b"k" * 32)
        self.assertEqual(synced, [self.dir] * 3)


class LedgerDurability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ledger"

    def tearDown(self):
        self.tmp.cleanup()

    def refused(self, case):
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, case).close()
        return caught.exception.reason

    def test_parent_synced_before_the_first_reservation(self):
        synced = []
        saved = ledger.sync_dir
        ledger.sync_dir = lambda d: synced.append((Path(d), (self.root / "00-K5.reserved").exists())) or saved(d)
        try:
            reservation = ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K5")
            reservation.make_run_dir()
            reservation.close()
        finally:
            ledger.sync_dir = saved
        self.assertIn((self.root.parent, False), synced)
        self.assertLess(synced.index((self.root.parent, False)), synced.index((self.root, True)))
        self.assertEqual(synced[-1], (self.root, True))

    def test_conflicting_duplicate_indexes(self):
        reservation = ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K5")
        reservation.record_outcome(SPEC, {"teardown_verified": True, "host_errors": [], "validator_passes": True})
        reservation.close()
        (self.root / "00-K1.reserved").write_text(json.dumps({"authorization": AUTH, "index": 0, "case": "K1"}))
        self.assertEqual(self.refused("K1"), "conflicting_entry")
        (self.root / "00-K1.reserved").unlink()
        (self.root / "00-K1.outcome").write_text(json.dumps({"authorization": AUTH, "index": 0, "case": "K1"}))
        self.assertEqual(self.refused("K1"), "conflicting_entry")

    def test_outcome_naming_another_case(self):
        ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K5").close()
        (self.root / "00-K1.outcome").write_text(json.dumps({
            "authorization": AUTH, "index": 0, "case": "K1", "teardown_verified": True, "host_errors": [],
            "validator_passes": True}))
        with self.assertRaises(ledger.LedgerRefusal) as caught:
            ledger.read_state(self.root, SPEC, clean.SPEC_SHA256)
        self.assertEqual(caught.exception.reason, "conflicting_entry")
        self.assertIn("names K1", caught.exception.detail)

    def test_reserved_start_without_outcome_blocks_and_is_never_released(self):
        ledger.reserve(self.root, SPEC, clean.SPEC_SHA256, "K5").close()
        for case in ("K1", "K5"):
            self.assertIn(self.refused(case), ("previous_teardown_ambiguous", "consumed"))
        self.assertTrue((self.root / "00-K5.reserved").exists())


class TrialCompletion(unittest.TestCase):
    def ledger_with(self, root, cases):
        for case in cases:
            reservation = ledger.reserve(root, SPEC, clean.SPEC_SHA256, case)
            run_dir = reservation.make_run_dir()
            if case == "K5":
                rec, data = k5_host_record(), b""
            else:
                data = recorder_channel(CASE_RECORDS[case]())
                rec = host_record(data, case)
                (run_dir / "channel.bin").write_bytes(data)
            (run_dir / "host-record.json").write_text(json.dumps(rec))
            (run_dir / "run.key").write_text(KEY.hex() + "\n")
            verdict = validate.validate(rec, data, KEY, case, CASES, PROFILE)
            reservation.record_outcome(SPEC, {"teardown_verified": True, "host_errors": [],
                                              "validator_passes": verdict["passes"],
                                              "job_result": verdict["job_result"]})
            reservation.close()

    def test_partial_trial_matches_but_is_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            self.ledger_with(root, ["K5", "K1"])
            doc = curate.curate(root, "abc123")
            self.assertTrue(doc["all_pass"])
            self.assertFalse(doc["trial_complete"])
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet):
                self.assertEqual(curate.main([str(Path(tmp) / "out.json"), "--commit", "abc", "--ledger",
                                              str(root)]), 1)

    def test_full_trial_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            self.ledger_with(root, SPEC["order"])
            doc = curate.curate(root, "abc123")
            self.assertTrue(doc["all_pass"], [r["verdict"]["reasons"] for r in doc["runs"]])
            self.assertTrue(doc["trial_complete"])
            self.assertEqual(doc["starts_used"], 5)
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet):
                self.assertEqual(curate.main([str(Path(tmp) / "out.json"), "--commit", "abc", "--ledger",
                                              str(root)]), 0)

    def test_failed_outcome_blocks_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            self.ledger_with(root, SPEC["order"])
            outcome = root / "04-K4.outcome"
            doc = json.loads(outcome.read_text())
            outcome.chmod(0o600)
            outcome.write_text(json.dumps(dict(doc, host_errors=["late"])))
            doc = curate.curate(root, "abc123")
            self.assertTrue(doc["all_pass"])
            self.assertFalse(doc["trial_complete"])


if __name__ == "__main__":
    unittest.main()
