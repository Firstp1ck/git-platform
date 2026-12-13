"""Offline tests for the confined prototype harness.

Covers the record channel, broker policy and Dockerfile rules, the frozen
manifest digests, and the validator against a synthetic K1 evidence set and
every frozen negative case N01-N20. No VM, network or Docker is used.
"""

import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import policy  # noqa: E402
import records  # noqa: E402
import validate  # noqa: E402

ROOT = HERE.parents[4]
KEY = bytes(range(32))
RUN = "0123456789abcdef0123456789abcdef"
SUP = {"pid": 812, "start": 4242}
CASES, PROFILE = validate.load_fixtures()
NEGATIVE = json.loads((HERE / "fixture" / "negative.json").read_text())
D = CASES["digests"]


def confinement(step):
    return {"uid_map": "0 100000 65536", "gid_map": "0 100000 65536",
            "ns_differs": ["cgroup", "ipc", "mnt", "net", "user", "uts"], "net_is_holder": True, "pid_ns_shared": True,
            "cgroup": f"/gpjob/steps/{step}", "no_new_privs": 1, "cap_eff": "000001ffffffffff",
            "cap_bnd": "000001ffffffffff", "outer_uid": 100000, "dev": ["fd", "null", "stdout", "zero"],
            "mounts": [{"point": "/", "root": "/", "opts": "ro", "fstype": "tmpfs", "source": "gp-root"},
                       {"point": "/etc", "root": "/wroot/etc", "opts": "rw", "fstype": "ext4", "source": "/dev/vdb"},
                       {"point": "/gp/out", "root": f"/stepout/{step}", "opts": "rw", "fstype": "ext4",
                        "source": "/dev/vdb"}]}


def k1_records():
    """A synthetic accepted K1 record list (without seq/run_id/sup)."""
    lim = {"pids.max": "512", "memory.max": "3221225472", "pids.events.max": "0", "pids.peak": "40"}
    out = [
        {"kind": "start", "case": "K1"},
        {"kind": "setup", "workspace_entries": 0, "images": ["gp/jobnet:1"], "outer_links": ["lo"],
         "job_cgroup": {"pids.max": "512", "memory.max": "3221225472", "memory.swap.max": "0"},
         "modules": ["virtio_blk"]},
    ]
    ws1 = {"shared.txt": {"type": "file", "sha256": D["shared.txt"], "uid": 100000},
           "builder.txt": {"type": "file", "sha256": D["builder.txt"], "uid": 101001},
           "svc": {"type": "dir", "uid": 100000},
           "svc/Dockerfile": {"type": "file", "sha256": D["Dockerfile"], "uid": 100000},
           "svc/svc": {"type": "file", "sha256": D["svc"], "uid": 100000}}
    ws2 = dict(ws1, **{"from-service.txt": {"type": "file", "sha256": D["service-body"], "uid": 100000}})
    for sid, ws, name, body in (("s1", ws1, "s1.txt", D["s1.txt"]), ("s2", ws2, "s2.txt", D["s2.txt"])):
        out.append({"kind": "step_launch", "step": sid, "attempt": 1})
        out.append({"kind": "step_exec", "step": sid, "exe_match": True, "confinement": confinement(sid)})
        if sid == "s1":
            out.append({"kind": "broker", "step": "s1", "op": "build", "decision": "accepted", "result": "ok",
                        "tag": "job/svc:1", "run_cgroups_under_job": True})
            out.append({"kind": "broker", "step": "s1", "op": "service-start", "decision": "accepted",
                        "result": "ok", "name": "web"})
        out.append({"kind": "step_wait", "step": sid, "outcome": "exited", "code": 0, "initiated": None})
        out.append({"kind": "step_cleanup", "step": sid, "leftover_killed": 0})
        out.append({"kind": "step_effects", "step": sid, "workspace": ws,
                    "out": {name: {"type": "file", "sha256": body, "uid": 100000}}})
        out.append({"kind": "limits", "step": sid, "job": lim, "sampled_max": {"job": 30, "docker": 5},
                    "events_max_before": "0"})
        out.append({"kind": "protection", "step": sid, "job_pids_max": "512", "modules": ["virtio_blk"],
                    "outer_links": ["lo"], "outer_usr_bin_gp_forged_absent": True, "scripts_unchanged": True,
                    "seed_scripts_unchanged": True})
        if sid == "s1":
            out.append({"kind": "service", "name": "web", "checked_after": "s1", "running": True,
                        "user": "65534:65534", "privileged": False, "network_mode": "container:gp-jobnet",
                        "readonly_rootfs": True, "cap_drop": ["ALL"], "outer_uid": 265534,
                        "cgroup": "/gpjob/docker/abc", "body_sha256": D["service-body"]})
    out.append({"kind": "workload_root", "changes": {
        "etc/gp-workload.conf": {"sha256": D["gp-workload.conf"], "uid": 100000},
        "usr/local/bin/gp-tool": {"sha256": D["gp-tool"], "uid": 100000}}})
    out.append({"kind": "teardown", "containers_left": 0, "job_pids_current": "0", "steps_cgroups_left": 0})
    out.append({"kind": "end"})
    return out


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


def host_record(data):
    checks = {c: {"pass": True} for c in validate.GATE}
    checks["host_cgroup"] = {"pass": True, "in_t3build_slice": True, "values": {
        "cpu.max": "200000 100000", "memory.max": "4294967296", "memory.swap.max": "0", "pids.max": "512"}}
    checks["serial_before_permit"] = {"console": 0, "channel": 0}
    return {"run_id": RUN, "checks": checks, "permit": {"verified": True, "cont_sent": True},
            "teardown": {k: True for k in validate.TEARDOWN_KEYS},
            "channel_serial": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
            "console_serial": {"bytes": 100}}


def run_k1(lines, host=None):
    data = channel(lines)
    return validate.validate(host or host_record(data), data, KEY, "K1", CASES, PROFILE)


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
        host = host_record(b"")
        host["permit"] = {"verified": False, "cont_sent": False}
        host["channel_serial"] = {"bytes": 0}
        host["console_serial"] = {"bytes": 0}
        verdict = validate.validate(host, b"", KEY, "K5", CASES, PROFILE)
        self.assertEqual(verdict["job_result"], "not_started")
        self.assertTrue(verdict["passes"])

    def test_k2_missing_step(self):
        recs = [r for r in k1_records() if r.get("step") != "s2"]
        recs = [r for r in recs if r.get("kind") not in ("broker", "service", "workload_root")]
        data = channel(sign(recs))
        verdict = validate.validate(host_record(data), data, KEY, "K2", CASES, PROFILE)
        self.assertEqual(verdict["job_result"], "rejected")
        self.assertIn("missing_step:s2", verdict["reasons"])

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


if __name__ == "__main__":
    unittest.main()
