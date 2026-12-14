"""Compile one frozen case into the Worker job message, then bind it to the gateway.

Usage: python3 -IB compile.py <case-id> <out-dir> [--key-file FILE]

1. Builds the runner-job.mjs spec from frozen/cases.json exactly as
   run_case.sh does for M0, and runs the read-only runner-job.mjs with the
   pinned parser (a compile, nothing is executed).
2. Replaces the M0 unsigned token with a gateway-signed HS256 token carrying
   the same Actions.Results scope, points the run service at the Worker
   listener and the results and cache services at the workload listener,
   and sets actions_uses_cache_service_v2 as the case says. The token is
   valid from now - CLOCK_SKEW to now + TOKEN_SECONDS by the injected clock;
   tests pass a fixed clock, a real start passes time.time. github.server_url,
   api_url and graphql_url name the workload listener, because steps (checkout)
   read them and the workload cannot reach the Worker listener.
3. Runs the second admission gate (admission.py) and refuses to write a job
   message it does not admit.

Writes job.json and compile.json (digests of every input and of the
message) to out-dir, which must not exist yet.
"""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SPIKE = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
import admission  # noqa: E402
import gateway  # noqa: E402

DEPS = "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps"
NODE = DEPS + "/node/node-v24.24.0-linux-x64/bin/node"
MODULES = DEPS + "/npm/node_modules"
WORKER_ORIGIN = "http://actions.localhost:8081/"
WORKLOAD_ORIGIN = "http://actions.localhost:8080/"
COMPILE_SECONDS = 60
# Watchdog 1260 s plus compile-to-boot slack; a token never outlives two hours.
TOKEN_SECONDS = 7200
CLOCK_SKEW = 60
FIXTURE_CLOCK = 1797150000
PINNED_ACTIONS = {
    "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
    "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830",
    "actions/upload-artifact@v4",
    "actions/download-artifact@v5",
}


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def load_cases():
    with open(os.path.join(HERE, "frozen", "cases.json")) as handle:
        return json.load(handle)


def repo_dir(case):
    comp = case["compile"]
    if comp.get("frozen_repo"):
        return os.path.join(HERE, "frozen", "repos", comp["repo"])
    return os.path.join(SPIKE, "repos", comp["repo"])


def build_spec(case):
    comp = case["compile"]
    with open(os.path.join(SPIKE, comp["event"])) as handle:
        event = json.load(handle)
    payload = event["payload"]
    spec = {"workflow": os.path.join(repo_dir(case), comp["workflow"]), "job": comp["job"],
            "eventName": event["event_name"], "event": payload,
            "repository": f"fixture-owner/{comp['repo']}", "sha": event.get("sha") or payload["after"],
            "ref": payload.get("ref", "refs/heads/main"), "serviceUrl": WORKER_ORIGIN,
            "serverUrl": WORKLOAD_ORIGIN.rstrip("/"),
            "inputs": comp.get("inputs") or payload.get("inputs") or {}, "needs": comp.get("needs", {}),
            "runId": comp["run_id"]}
    if "matrix" in comp:
        spec["matrix"] = comp["matrix"]
        spec["jobIndex"] = comp.get("job_index", 0)
        spec["jobTotal"] = comp.get("job_total", 1)
    return spec


def backend_ids(message):
    """The run and job backend IDs runner-job.mjs put in the M0 token scope."""
    token = message["resources"]["endpoints"][0]["authorization"]["parameters"]["AccessToken"]
    claims = json.loads(gateway._unb64(token.split(".")[1]))
    for scope in claims["scp"].split():
        parts = scope.split(":")
        if parts[0] == "Actions.Results":
            return parts[1], parts[2]
    raise ValueError("no Actions.Results scope in the compiled token")


def guid(run_id, label):
    """runner-job.mjs guid(): sha256("gp-m0:<runId>:<label>") formatted as a UUID."""
    h = hashlib.sha256(f"gp-m0:{run_id}:{label}".encode()).hexdigest()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def job_backend_of(case):
    comp = case["compile"]
    matrix = json.dumps(comp.get("matrix"), separators=(",", ":"))
    return guid(comp["run_id"], f"job:{comp['job']}:{matrix}")


def readable_jobs(case, cases):
    """Job backends whose artifacts this job may read (expected/transport-r3.json actor B).

    Only the source named by imports_service_state counts, and only when it
    ran in the same run and this job lists it under needs. A job in another
    run (W12) or without needs (actor C) reads nothing.
    """
    source_id = case.get("imports_service_state")
    if not source_id:
        return []
    source = cases["cases"][source_id]
    if source["compile"]["run_id"] != case["compile"]["run_id"]:
        return []
    if source["compile"]["job"] not in case["compile"].get("needs", {}):
        return []
    return [job_backend_of(source)]


def _set_github(message, key, value):
    for item in message["contextData"]["github"]["d"]:
        if item["k"] == key:
            item["v"] = value
            return
    raise ValueError(f"github.{key} missing from the compiled context")


def token_window(clock):
    now = int(clock())
    return now - CLOCK_SKEW, now + TOKEN_SECONDS


def bind(message, key, cache_v2, clock=time.time):
    run_backend, job_backend = backend_ids(message)
    not_before, expires = token_window(clock)
    token = gateway.mint_token(key, run_backend, job_backend, not_before, expires)
    _set_github(message, "api_url", WORKLOAD_ORIGIN + "api")
    _set_github(message, "graphql_url", WORKLOAD_ORIGIN + "graphql")
    endpoint = message["resources"]["endpoints"][0]
    endpoint["url"] = WORKER_ORIGIN + "run/"
    endpoint["authorization"]["parameters"]["AccessToken"] = token
    endpoint["data"] = {"CacheServerUrl": WORKLOAD_ORIGIN, "ResultsServiceUrl": WORKLOAD_ORIGIN}
    message["variables"]["system.github.token"]["value"] = token
    if cache_v2:
        message["variables"]["actions_uses_cache_service_v2"] = {"value": "true"}
    else:
        message["variables"].pop("actions_uses_cache_service_v2", None)
    return run_backend, job_backend, not_before, expires


def compile_case(case_id, out_dir, key, clock=time.time):
    cases = load_cases()
    case = cases["cases"][case_id]
    os.makedirs(out_dir)
    spec = build_spec(case)
    spec_path = os.path.join(out_dir, "spec.json")
    with open(spec_path, "w") as handle:
        json.dump(spec, handle)
    done = subprocess.run([NODE, os.path.join(SPIKE, "harness", "runner-job.mjs"), MODULES, spec_path],
                          capture_output=True, timeout=COMPILE_SECONDS, env={"PATH": "/usr/bin", "LANG": "C.UTF-8"})
    if done.returncode != 0:
        raise SystemExit(f"runner-job.mjs failed: {done.stderr.decode(errors='replace')[-2000:]}")
    message = json.loads(done.stdout)
    run_backend, job_backend, not_before, expires = bind(message, key,
                                                         case["compile"].get("cache_service_v2", True), clock)
    if job_backend != job_backend_of(case):
        raise SystemExit("compiled job backend differs from the derived one")
    refusals = admission.scan(message, repo_dir(case), PINNED_ACTIONS)
    record = {"case": case_id, "spec_sha256": sha256_file(spec_path),
              "workflow_sha256": sha256_file(spec["workflow"]), "run_backend": run_backend,
              "job_backend": job_backend, "admission": refusals, "not_before": not_before,
              "expires": expires, "readable_jobs": readable_jobs(case, cases),
              "runner_job_sha256": sha256_file(os.path.join(SPIKE, "harness", "runner-job.mjs"))}
    if refusals:
        record["admitted"] = False
        with open(os.path.join(out_dir, "compile.json"), "w") as handle:
            json.dump(record, handle, indent=1, sort_keys=True)
        return record
    data = (json.dumps(message, indent=1) + "\n").encode()
    with open(os.path.join(out_dir, "job.json"), "wb") as handle:
        handle.write(data)
    record.update(admitted=True, job_sha256=hashlib.sha256(data).hexdigest())
    with open(os.path.join(out_dir, "compile.json"), "w") as handle:
        json.dump(record, handle, indent=1, sort_keys=True)
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("case")
    parser.add_argument("out")
    parser.add_argument("--key-file", help="per-run gateway key (32 bytes); a fresh one is drawn otherwise")
    args = parser.parse_args()
    key = open(args.key_file, "rb").read() if args.key_file else secrets.token_bytes(32)
    if len(key) != 32:
        raise SystemExit("gateway key must be 32 bytes")
    record = compile_case(args.case, args.out, key)
    print(json.dumps(record, sort_keys=True))
    return 0 if record["admitted"] else 3


if __name__ == "__main__":
    sys.exit(main())
