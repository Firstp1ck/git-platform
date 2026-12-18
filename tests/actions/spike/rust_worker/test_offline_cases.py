#!/usr/bin/env python3
"""Offline end-to-end parity test of the Rust gp-worker against frozen cases W02-W12.

Drives the real compiled Rust binary through the real ProcessChannel pipe protocol
(wdomain.WorkerProcess), real gp-wlaunch shims, real wserver.LaunchServer, real
wiproto.decide(), real gateway.Gateway, real pinned actions (checkout, upload-artifact,
download-artifact, cache), and real Node 24 — all inside a temporary scratch directory
on the host with no VM boot and no external network access.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SPIKE = os.path.dirname(HERE)
WI = os.path.join(SPIKE, "harness", "worker_integration")
CONFINED = os.path.join(SPIKE, "harness", "confined")
sys.path.insert(0, WI)
sys.path.insert(0, CONFINED)
sys.path.insert(0, os.path.join(SPIKE, "harness"))

import cmdfiles  # noqa: E402
import compile as wcompile  # noqa: E402
import gateway as wgateway  # noqa: E402
import wdomain  # noqa: E402
import wiproto  # noqa: E402
import wseed  # noqa: E402
import wserver  # noqa: E402
import wtrial  # noqa: E402
import wvalidate  # noqa: E402

DEPS = "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps"
REAL_NODE = DEPS + "/node/node-v24.24.0-linux-x64/bin/node"
RUST_BIN = os.environ.get(
    "GP_RUST_WORKER_BIN",
    "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-rust-worker-target/release/gp-worker",
)

REVIEWED_ACTIONS = {
    "actions/upload-artifact@v4": "ea165f8d65b6e75b540449e92b4886f43607fa02",
    "actions/download-artifact@v5": "634f93cb2916e3fdff6788551b99b062d0335ce0",
}


class HostDouble:
    """In-process equivalent of guest/double.mjs scoped strictly to a scratch directory."""

    def __init__(self, actions_dir, git_dir, state_dir, origin):
        self.actions_dir = actions_dir
        self.git_dir = git_dir
        self.state_dir = state_dir
        self.origin = origin.rstrip("/")
        os.makedirs(os.path.join(state_dir, "blobs"), exist_ok=True)
        self.state_path = os.path.join(state_dir, "state.json")
        if os.path.exists(self.state_path):
            with open(self.state_path) as h:
                self.state = json.load(h)
        else:
            self.state = {"artifacts": [], "caches": [], "nextId": 1}
            self._save()
        self.lock = threading.Lock()

    def _save(self):
        with open(self.state_path, "w") as h:
            json.dump(self.state, h, indent=1)

    def __call__(self, method, target, headers, body):
        parts = urlsplit(target)
        path = parts.path
        qs = parse_qs(parts.query)

        if path == "/run/completejob" and method == "POST":
            return 200, {"content-type": "application/json"}, b"{}"
        if path == "/run/renewjob" and method == "POST":
            return 200, {"content-type": "application/json"}, b'{"lockedUntil":"2099-01-01T00:00:00Z"}'
        if re.fullmatch(r"/actions/build/[^/]+/jobs/[^/]+/runnerresolve/actions", path) and method == "POST":
            req = json.loads(body or b"{}")
            infos = {}
            for a in req.get("actions", []):
                key = f"{a['action']}@{a['version']}"
                sha = REVIEWED_ACTIONS.get(key) or (a["version"] if re.fullmatch(r"[0-9a-f]{40}", a["version"]) else None)
                if not sha:
                    continue
                tar_path = os.path.join(self.actions_dir, a["action"], f"{sha}.tar.gz")
                if not os.path.isfile(tar_path):
                    continue
                infos[key] = {
                    "name": a["action"],
                    "resolved_name": a["action"],
                    "resolved_sha": sha,
                    "version": a["version"],
                    "tar_url": f"{self.origin}/actions-tarball/{a['action']}/{sha}.tar.gz",
                    "zip_url": "",
                    "authentication": None,
                }
            return 200, {"content-type": "application/json"}, json.dumps({"actions": infos}).encode()

        if path.startswith("/actions-tarball/") and method == "GET":
            rel = path[len("/actions-tarball/"):]
            full = os.path.join(self.actions_dir, rel)
            if os.path.isfile(full):
                return 200, {"content-type": "application/gzip"}, open(full, "rb").read()
            return 404, {}, b""

        tw = re.fullmatch(r"/twirp/([^/]+)/([^/]+)", path)
        if tw:
            return self._twirp(tw.group(1), tw.group(2), json.loads(body or b"{}"))

        if path.startswith("/blob/"):
            return self._blob(method, path[len("/blob/"):], qs, body)

        gm = re.fullmatch(r"/([^/]+)/([^/]+?)(?:\.git)?/(info/refs|git-upload-pack)", path)
        if gm:
            return self._git(method, gm.group(1), gm.group(2), gm.group(3), parts.query, headers, body)

        return 404, {"content-type": "application/json"}, b'{"message":"not found"}'

    def _twirp(self, service, rpc, body):
        with self.lock:
            if service == wgateway.ARTIFACT:
                if rpc == "CreateArtifact":
                    aid = str(self.state["nextId"])
                    self.state["nextId"] += 1
                    self.state["artifacts"].append({
                        "id": aid, "name": body["name"],
                        "run": body["workflow_run_backend_id"],
                        "job": body["workflow_job_run_backend_id"],
                        "finalized": False, "size": 0,
                    })
                    self._save()
                    return 200, {"content-type": "application/json"}, json.dumps({
                        "ok": True, "signed_upload_url": f"{self.origin}/blob/artifact-{aid}?sig=m0",
                    }).encode()
                if rpc == "FinalizeArtifact":
                    for a in self.state["artifacts"]:
                        if a["name"] == body["name"] and a["run"] == body["workflow_run_backend_id"] and not a["finalized"]:
                            a["finalized"] = True
                            a["size"] = int(body["size"])
                            a["hash"] = body.get("hash")
                            self._save()
                            return 200, {"content-type": "application/json"}, json.dumps({
                                "ok": True, "artifact_id": a["id"],
                            }).encode()
                    return 404, {"content-type": "application/json"}, b'{"code":"not_found"}'
                if rpc == "ListArtifacts":
                    wrapped = lambda v: v.get("value") if isinstance(v, dict) else v
                    nf = wrapped(body.get("name_filter"))
                    idf = wrapped(body.get("id_filter"))
                    items = [a for a in self.state["artifacts"] if a["finalized"] and a["run"] == body["workflow_run_backend_id"]]
                    if nf:
                        items = [a for a in items if a["name"] == nf]
                    if idf:
                        items = [a for a in items if a["id"] == str(idf)]
                    out = [{
                        "workflow_run_backend_id": a["run"],
                        "workflow_job_run_backend_id": a["job"],
                        "database_id": a["id"],
                        "name": a["name"],
                        "size": str(a["size"]),
                        "created_at": "2026-12-14T00:00:00Z",
                        **({"digest": a["hash"]} if a.get("hash") else {}),
                    } for a in items]
                    return 200, {"content-type": "application/json"}, json.dumps({"artifacts": out}).encode()
                if rpc == "GetSignedArtifactURL":
                    for a in self.state["artifacts"]:
                        if a["finalized"] and a["name"] == body["name"] and a["run"] == body["workflow_run_backend_id"]:
                            return 200, {"content-type": "application/json"}, json.dumps({
                                "signed_url": f"{self.origin}/blob/artifact-{a['id']}?sig=m0",
                            }).encode()
                    return 404, {"content-type": "application/json"}, b'{"code":"not_found"}'

            if service == wgateway.CACHE:
                if rpc == "GetCacheEntryDownloadURL":
                    keys = [body["key"], *(body.get("restore_keys") or [])]
                    for i, k in enumerate(keys):
                        hits = [c for c in self.state["caches"]
                                if c["finalized"] and c["version"] == body["version"]
                                and (c["key"] == k if i == 0 else c["key"].startswith(k))]
                        if hits:
                            hit = hits[-1]
                            return 200, {"content-type": "application/json"}, json.dumps({
                                "ok": True,
                                "signed_download_url": f"{self.origin}/blob/cache-{hit['id']}?sig=m0",
                                "matched_key": hit["key"],
                            }).encode()
                    return 200, {"content-type": "application/json"}, json.dumps({
                        "ok": False, "signed_download_url": "", "matched_key": "",
                    }).encode()
                if rpc == "CreateCacheEntry":
                    if any(c["key"] == body["key"] and c["version"] == body["version"] for c in self.state["caches"]):
                        return 409, {"content-type": "application/json"}, b'{"code":"already_exists"}'
                    cid = str(self.state["nextId"])
                    self.state["nextId"] += 1
                    self.state["caches"].append({
                        "id": cid, "key": body["key"], "version": body["version"], "finalized": False,
                    })
                    self._save()
                    return 200, {"content-type": "application/json"}, json.dumps({
                        "ok": True, "signed_upload_url": f"{self.origin}/blob/cache-{cid}?sig=m0",
                    }).encode()
                if rpc == "FinalizeCacheEntryUpload":
                    for c in self.state["caches"]:
                        if c["key"] == body["key"] and c["version"] == body["version"] and not c["finalized"]:
                            c["finalized"] = True
                            c["size"] = int(body["size_bytes"])
                            self._save()
                            return 200, {"content-type": "application/json"}, json.dumps({
                                "ok": True, "entry_id": c["id"],
                            }).encode()
                    return 404, {"content-type": "application/json"}, b'{"code":"not_found"}'
        return 404, {"content-type": "application/json"}, b'{"code":"not_found"}'

    def _blob(self, method, name, qs, body):
        clean = re.sub(r"[^a-z0-9-]", "", name)
        path = os.path.join(self.state_dir, "blobs", clean)
        comp = qs.get("comp", [None])[0]
        if method == "PUT" and comp == "block":
            bid = base64.b64decode(qs["blockid"][0]).hex()
            with open(f"{path}.block.{bid}", "wb") as h:
                h.write(body)
            return 201, {}, b""
        if method == "PUT" and comp == "blocklist":
            ids = [base64.b64decode(m).hex() for m in re.findall(rb"<(?:Latest|Uncommitted|Committed)>([^<]+)<", body)]
            with open(path, "wb") as out:
                for bid in ids:
                    out.write(open(f"{path}.block.{bid}", "rb").read())
            return 201, {}, b""
        if method == "PUT":
            with open(path, "wb") as h:
                h.write(body)
            return 201, {}, b""
        if method in ("GET", "HEAD"):
            if not os.path.isfile(path):
                return 404, {}, b""
            data = open(path, "rb").read()
            hdrs = {"content-type": "application/octet-stream", "x-ms-blob-type": "BlockBlob"}
            return 200, hdrs, (data if method == "GET" else b"")
        return 405, {}, b""

    def _git(self, method, owner, repo, op, query, headers, body):
        repo_path = os.path.join(self.git_dir, owner, f"{repo}.git")
        if not os.path.isdir(repo_path):
            return 404, {}, b""
        env = {
            "GIT_PROJECT_ROOT": self.git_dir,
            "GIT_HTTP_EXPORT_ALL": "1",
            "REQUEST_METHOD": method,
            "PATH_INFO": f"/{owner}/{repo}.git/{op}",
            "QUERY_STRING": query,
            "CONTENT_TYPE": headers.get("content-type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "GIT_PROTOCOL": headers.get("git-protocol", ""),
            "HTTP_GIT_PROTOCOL": headers.get("git-protocol", ""),
            "REMOTE_ADDR": "127.0.0.1",
            "PATH": "/usr/bin",
        }
        proc = subprocess.run(["/usr/lib/git-core/git-http-backend"], input=body, capture_output=True, timeout=30, env=env)
        raw = proc.stdout
        split = raw.index(b"\r\n\r\n")
        hdrs = {}
        status = 200
        for line in raw[:split].decode().split("\r\n"):
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.lower() == "status":
                status = int(v.strip().split()[0])
            else:
                hdrs[k.strip()] = v.strip()
        return status, hdrs, raw[split + 4:]


class HostHandle:
    def __init__(self, proc, plan, on_stream, executor):
        self.proc = proc
        self.plan = plan
        self.executor = executor
        self.t1 = threading.Thread(target=self._pump, args=(1, proc.stdout, on_stream), daemon=True)
        self.t2 = threading.Thread(target=self._pump, args=(2, proc.stderr, on_stream), daemon=True)
        self.t1.start()
        self.t2.start()

    def _pump(self, fd_num, pipe, on_stream):
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            on_stream(chunk, fd_num)

    def wait(self, deadline, on_tick=None):
        while self.proc.poll() is None:
            if time.monotonic() > deadline:
                self.proc.kill()
                break
            if on_tick:
                on_tick()
            time.sleep(0.02)
        rc = self.proc.wait(timeout=10)
        self.t1.join(5)
        self.t2.join(5)
        idx = self.plan["index"]
        cf_record = {}
        for key, path in self.plan.get("command_files", {}).items():
            if os.path.isfile(path):
                data = open(path, "rb").read()
                if data:
                    cf_record[key] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if cf_record:
            self.executor.command_file_hashes[str(idx)] = cf_record
        outcome = {"outcome": "signaled", "signal": -rc} if rc < 0 else {"outcome": "exited", "code": rc}
        self.executor.launches.append({"index": idx, "plan": self.plan, "outcome": outcome})
        return outcome

    def cancel(self, sig_name, reason="client"):
        sig = signal.SIGINT if sig_name == "SIGINT" else signal.SIGTERM
        try:
            os.killpg(self.proc.pid, sig)
        except OSError:
            pass


class HostExecutor:
    """Host-side supervisor executor for offline parity testing (runs real bash/node24)."""

    def __init__(self, real_node, real_bash="/usr/bin/bash"):
        self.real_node = real_node
        self.real_bash = real_bash
        self.launches = []
        self.command_file_hashes = {}
        self.on_exec = None

    def start(self, plan, on_stream):
        argv = list(plan["workload_argv"])
        argv[0] = self.real_node if plan["kind"] == "node" else self.real_bash
        env = dict(plan["env"])
        env["PATH"] = "/usr/bin:/bin"
        env["HOME"] = os.path.dirname(plan["cwd"])
        proc = subprocess.Popen(
            argv, cwd=plan["cwd"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        if self.on_exec:
            self.on_exec(plan["index"], time.monotonic())
        return HostHandle(proc, plan, on_stream, self)


def free_tcp_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(64)
    return s, s.getsockname()[1]


def run_case(case_id, cases, root, actions_dir, state_exports):
    case = cases["cases"][case_id]
    cdir = os.path.join(root, case_id)
    os.makedirs(cdir)

    gw_key = secrets.token_bytes(32)
    compile_dir = os.path.join(cdir, "compile")
    compiled = wcompile.compile_case(case_id, compile_dir, gw_key)
    assert compiled["admitted"], f"{case_id} not admitted"

    # Spin up local gateway listeners on ephemeral ports so nothing collides with 8080/8081.
    worker_sock, worker_port = free_tcp_socket()
    workload_sock, workload_port = free_tcp_socket()
    worker_origin = f"http://127.0.0.1:{worker_port}"
    workload_origin = f"http://actions.localhost:{workload_port}"

    # Rewrite compiled job URLs to our ephemeral localhost ports (preserving token + claims).
    job_path = os.path.join(compile_dir, "job.json")
    job_msg = json.load(open(job_path))
    ep = job_msg["resources"]["endpoints"][0]
    ep["url"] = worker_origin + "/run/"
    ep["data"]["CacheServerUrl"] = workload_origin + "/"
    ep["data"]["ResultsServiceUrl"] = workload_origin + "/"
    job_msg["variables"]["system.github.launch_endpoint"]["value"] = worker_origin + "/launch/"
    for item in job_msg["contextData"]["github"]["d"]:
        if item["k"] == "server_url":
            item["v"] = workload_origin
        elif item["k"] == "api_url":
            item["v"] = workload_origin + "/api"
        elif item["k"] == "graphql_url":
            item["v"] = workload_origin + "/graphql"

    # Prepare git repos if needed.
    git_dir = os.path.join(cdir, "git")
    os.makedirs(git_dir, exist_ok=True)
    import verify_fixtures
    for repo in case.get("git_repos") or []:
        os.makedirs(os.path.join(git_dir, "fixture-owner"), exist_ok=True)
        verify_fixtures.build_companion(repo, os.path.join(git_dir, "fixture-owner", f"{repo}.git"))

    # Prepare service double state (fresh or imported).
    state_dir = os.path.join(cdir, "double-state")
    imp = case.get("imports_service_state")
    if imp:
        shutil.copytree(state_exports[imp], state_dir)
    else:
        os.makedirs(state_dir)

    double = HostDouble(actions_dir, git_dir, state_dir, "http://upstream.local:9999")
    gw = wgateway.Gateway(
        gw_key, compiled["run_backend"], compiled["job_backend"],
        [f"fixture-owner/{r}" for r in (case.get("git_repos") or [])],
        double, "http://upstream.local:9999", workload_origin,
        readable_jobs=compiled["readable_jobs"],
        artifact_lookup=wgateway.StateLookup(os.path.join(state_dir, "state.json")),
        worker_origin=worker_origin,
    )
    srv_worker = wdomain.serve(gw, "worker", worker_sock)
    srv_workload = wdomain.serve(gw, "workload", workload_sock)

    # Set up runner directory with Rust binary and gp-wlaunch shims.
    runner_root = os.path.join(cdir, "runner")
    work_dir = os.path.join(runner_root, "_work")
    temp_dir = os.path.join(work_dir, "_temp")
    repo_name = case["compile"]["repo"]
    workspace_dir = os.path.join(work_dir, repo_name, repo_name)
    shim_dir = os.path.join(cdir, "shim")
    shim_state = os.path.join(cdir, "shim-state")
    node_shim_dir = os.path.join(runner_root, "externals", "node24", "bin")
    for d in (os.path.join(runner_root, "bin"), temp_dir, os.path.join(work_dir, "_actions"),
              workspace_dir, shim_dir, shim_state, node_shim_dir):
        os.makedirs(d, exist_ok=True)

    worker_bin = os.path.join(runner_root, "bin", "Runner.Worker")
    shutil.copyfile(RUST_BIN, worker_bin)
    os.chmod(worker_bin, 0o755)

    with open(os.path.join(runner_root, ".runner"), "w") as h:
        json.dump(wdomain.runner_file(worker_origin), h)

    # Place gp-wlaunch as both shim/bash and runner/externals/node24/bin/node.
    wlaunch_src = os.path.join(WI, "gp-wlaunch")
    sock_path = os.path.join(cdir, "w.sock")
    fault = (case.get("fault") or {}).get("client_suppress_launch")
    cfg = {"socket": sock_path, "state_dir": shim_state}
    if fault:
        cfg["fault_suppress_launch"] = fault
    for target_dir, bin_name in ((shim_dir, "bash"), (node_shim_dir, "node")):
        dst = os.path.join(target_dir, bin_name)
        shutil.copyfile(wlaunch_src, dst)
        os.chmod(dst, 0o755)
        with open(os.path.join(target_dir, "gp-wlaunch.json"), "w") as h:
            json.dump(cfg, h)

    layout = wiproto.Layout(runner_root, work_dir, temp_dir, workspace_dir, os.path.join(shim_dir, "bash"))
    pins = wseed.node_pins(case)
    executor = HostExecutor(REAL_NODE)
    records = []

    def emit(kind, **fields):
        records.append({"kind": kind, **fields})

    fixture_env_cfg = wseed.fixture_env(case)
    fixture_tok = wgateway.mint_token(gw_key, compiled["run_backend"], compiled["job_backend"],
                                      compiled["not_before"], compiled["expires"]) if fixture_env_cfg else None

    def before_launch(plan):
        if fixture_env_cfg and plan["kind"] == "shell" and plan["script_sha256"] == fixture_env_cfg["script_sha256"]:
            return {"ACTIONS_RESULTS_URL": workload_origin + "/", "ACTIONS_RUNTIME_TOKEN": fixture_tok}
        return {}

    drop_result = 1 if fault else None
    server = wserver.LaunchServer(sock_path, layout, pins, executor, emit)
    executor.on_exec = server.note_exec
    server.env_overlay = before_launch
    if drop_result is not None:
        server.faults["drop_result"] = drop_result
    server.start()

    diag_path = os.path.join(cdir, "worker-diag.log")
    diag_fd = os.open(diag_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    env = {"PATH": f"{shim_dir}:/usr/bin", "HOME": runner_root, "LANG": "C.UTF-8"}
    wp = wdomain.WorkerProcess([worker_bin, "spawnclient", "7", "8"], env)
    try:
        wp.start(diag_fd, diag_fd)
    finally:
        os.close(diag_fd)

    cancel_cfg = case.get("cancel")
    cancel_thread = None

    def send_cancel_later():
        want = cancel_cfg["after_launch"]
        delay = min(cancel_cfg["delay_seconds"], 1.5)  # keep host test snappy while still mid-sleep
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            t0 = server.launch_started_at(want)
            if t0 is not None:
                time.sleep(delay)
                wp.send(wdomain.MESSAGE_CANCEL, "")
                return
            time.sleep(0.05)

    try:
        wp.send(wdomain.MESSAGE_JOB, json.dumps(job_msg))
        if cancel_cfg:
            cancel_thread = threading.Thread(target=send_cancel_later, daemon=True)
            cancel_thread.start()
        else:
            wp.close_input()
        wait_res = {"exit": None}
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            got_pid, st = os.waitpid(wp.pid, os.WNOHANG)
            if got_pid == wp.pid:
                wait_res = {"exit": os.waitstatus_to_exitcode(st)}
                break
            time.sleep(0.05)
        else:
            os.kill(wp.pid, signal.SIGKILL)
            os.waitpid(wp.pid, 0)
    finally:
        if cancel_thread:
            cancel_thread.join(5)
        wp.close()
        server.stop()
        srv_worker.shutdown()
        srv_workload.shutdown()
        srv_worker.server_close()
        srv_workload.server_close()

    if case.get("exports_service_state"):
        exp_dir = os.path.join(cdir, "exported-state")
        shutil.copytree(state_dir, exp_dir)
        state_exports[case_id] = exp_dir

    # Verify against frozen expectations!
    exp = case["expected"]
    diag_text = open(diag_path).read()
    errors = []

    # 0. Secret redaction: neither the runtime token, its Git Basic auth encoding, nor ::add-mask::
    # payloads may ever appear in worker-diag.log.
    raw_token = ep["authorization"]["parameters"]["AccessToken"]
    basic_cred = base64.b64encode(f"x-access-token:{raw_token}".encode()).decode()
    if raw_token in diag_text:
        errors.append("secret_leak: raw runtime token found in worker-diag.log")
    if basic_cred in diag_text:
        errors.append("secret_leak: base64 git basic credential found in worker-diag.log")
    if "::add-mask::" in diag_text:
        errors.append("secret_leak: unsuppressed ::add-mask:: line found in worker-diag.log")

    # 1. Worker exit code and completejob claim
    want_job_res = exp["job_result"]
    got_exit = wait_res.get("exit")
    got_res = wvalidate.WORKER_EXIT_RESULT.get(got_exit)
    if got_res != want_job_res:
        errors.append(f"worker_exit={got_exit} ({got_res}) != expected {want_job_res}")

    decisions = gw.observations()
    completions = [d for d in decisions if d.get("decision") == "worker:completejob"]
    if len(completions) != 1 or wvalidate.CLAIM_RESULT.get(str(completions[0].get("conclusion", "")).lower()) != want_job_res:
        errors.append(f"completejob mismatch: {completions}")

    # 2. Launches (except W11 where launch 2 is intentionally suppressed by fault)
    exp_launches = exp["launches"]
    got_starts = [r for r in records if r["kind"] == "launch_start"]
    if case_id == "W11":
        if len(got_starts) != 1:
            errors.append(f"W11 expected 1 observed launch (2nd suppressed), got {len(got_starts)}")
        replays = [r for r in records if r["kind"] == "launch_replay"]
        if len(replays) != 1:
            errors.append(f"W11 expected 1 launch_replay, got {len(replays)}")
    else:
        if len(got_starts) != len(exp_launches):
            errors.append(f"launch count {len(got_starts)} != expected {len(exp_launches)}")
        for i, want in enumerate(exp_launches):
            if i >= len(got_starts):
                break
            got = got_starts[i]
            if got.get("launch_kind") != want["kind"]:
                errors.append(f"launch {i+1} kind {got.get('launch_kind')} != {want['kind']}")
            if want["kind"] == "shell":
                if got.get("template") != want["template"]:
                    errors.append(f"launch {i+1} template {got.get('template')} != {want['template']}")
                if got.get("script_sha256") != want["script_sha256"]:
                    errors.append(f"launch {i+1} script_sha256 {got.get('script_sha256')} != {want['script_sha256']}")
            else:
                if got.get("entry_sha256") != want["entry_sha256"]:
                    errors.append(f"launch {i+1} entry_sha256 {got.get('entry_sha256')} != {want['entry_sha256']}")
                if not str(got.get("entry_path", "")).endswith("/" + want["entry"]):
                    errors.append(f"launch {i+1} entry_path {got.get('entry_path')} doesn't end with /{want['entry']}")
                if want.get("stage") and got.get("stage") != want["stage"]:
                    errors.append(f"launch {i+1} stage {got.get('stage')} != {want['stage']}")
            if i >= len(executor.launches):
                errors.append(f"launch {i+1} never completed")
                continue
            end_out = executor.launches[i]["outcome"]
            want_out = want["outcome"]
            if "exited" in want_out:
                if end_out.get("outcome") != "exited" or end_out.get("code") != want_out["exited"]:
                    errors.append(f"launch {i+1} outcome {end_out} != {want_out}")
            elif "any_of" in want_out:
                sig_map = {"SIGINT": signal.SIGINT.value, "SIGTERM": signal.SIGTERM.value}
                ok_any = any(
                    (end_out.get("outcome") == "signaled" and end_out.get("signal") == sig_map.get(o.get("signaled")))
                    or (end_out.get("outcome") == "exited" and end_out.get("code") == o.get("exited"))
                    for o in want_out["any_of"]
                )
                if not ok_any:
                    errors.append(f"launch {i+1} outcome {end_out} not in {want_out}")

    # 3. Command files
    for idx_str, want_cf in exp.get("command_files", {}).items():
        got_cf = executor.command_file_hashes.get(idx_str, {})
        if got_cf != want_cf:
            errors.append(f"command_files[{idx_str}] {got_cf} != {want_cf}")

    # 4. Workspace files
    ws_exp = exp.get("workspace_after", {})
    for rel, meta in ws_exp.get("present", {}).items():
        fp = os.path.join(workspace_dir, rel)
        if not os.path.isfile(fp):
            errors.append(f"workspace missing {rel}")
        else:
            data = open(fp, "rb").read()
            h = hashlib.sha256(data).hexdigest()
            if len(data) != meta["size"] or h != meta["sha256"]:
                errors.append(f"workspace {rel}: got ({len(data)}, {h}) != ({meta['size']}, {meta['sha256']})")
    for rel in ws_exp.get("absent", []):
        if os.path.exists(os.path.join(workspace_dir, rel)):
            errors.append(f"workspace unexpected file {rel}")

    # 5. Gateway decisions
    gw_exp = exp.get("gateway", {})
    for req_pat in gw_exp.get("required", []):
        if not any(wgateway.decision_matches(d["decision"], req_pat) for d in decisions):
            errors.append(f"gateway missing required {req_pat}; got {[d['decision'] for d in decisions]}")
    for forb_pat in gw_exp.get("forbidden", []):
        for d in decisions:
            if wgateway.decision_matches(d["decision"], forb_pat):
                errors.append(f"gateway forbidden {forb_pat} matched {d['decision']}")

    return errors, len(got_starts), diag_text


def main():
    assert os.path.isfile(RUST_BIN), f"Rust binary not found: {RUST_BIN}"
    cases = wtrial.load_cases()
    manifest = json.load(open(os.path.join(SPIKE, "..", "compatibility", "manifest.json")))

    scratch = tempfile.mkdtemp(prefix="gp-rust-offline-", dir="/mnt/SSD_NVME_4TB/Development/Build/tmp")
    try:
        actions_seed = os.path.join(scratch, "actions-seed")
        os.makedirs(actions_seed)
        wseed.action_archives(actions_seed, manifest)
        actions_dir = os.path.join(actions_seed, "actions")

        state_exports = {}
        all_ok = True
        for case_id in cases["order"]:
            if case_id == "W01":
                continue  # W01 tests host permit refusal before VM boots
            t0 = time.monotonic()
            errors, n_launches, diag = run_case(case_id, cases, scratch, actions_dir, state_exports)
            dt = time.monotonic() - t0
            status = "PASS" if not errors else "FAIL"
            print(f"{case_id}: {status} ({n_launches} launches, {dt:.2f}s)")
            if errors:
                all_ok = False
                for e in errors:
                    print(f"  ERROR: {e}")
                if diag.strip():
                    print("  DIAG:", diag.strip()[:1200])
        return 0 if all_ok else 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
