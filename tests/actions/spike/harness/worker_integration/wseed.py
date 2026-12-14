"""Build the read-only seed of one Worker integration case on the host.

The seed becomes the second virtio disk (an ISO image) the guest mounts at
/mnt. wsupervisor.py is copied as supervisor.py so the confined boot line
and command-line check apply unchanged. Every input is checked against its
pin before it is copied, and the copy is checked again:

  runner.tar.gz       the stock actions-runner 2.339.0 distribution (frozen pins)
  gp-wenter           compiled here, static, from gp-wenter.c
  *.py, gp-wlaunch    the guest modules of this harness and confined/records.py
  double.mjs          guest/double.mjs (read-only, reused unchanged)
  job.json            the compiled, bound job message (compile.py), by digest
  packages/           the five pinned Git packages (evidence/pins.json guest_packages)
  actions/            pinned action archives from the parent's mirrors; the
                      mirror commit and tree must match the action manifest
  git/                the case's companion repositories, rebuilt and verified
                      by commit (verify_fixtures.build_companion)
  service-import.tar  for an importing case: the export of its source case,
                      by the digest the host read from that run's records
  plan.json           everything the supervisor needs, no secrets but the
  run.key             per-run record key and
  gateway.key         per-run gateway key (the supervisor unmounts /mnt
                      before the Worker starts)

Nothing here starts a process other than gcc, git and the reused fixture
builders; nothing touches a ledger.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
SPIKE = os.path.dirname(HARNESS)
ACTIONS_DIR = os.path.dirname(SPIKE)
sys.path.insert(0, HERE)
sys.path.insert(0, HARNESS)
import gateway  # noqa: E402
import wbudget  # noqa: E402
import wtrial  # noqa: E402
import wvalidate  # noqa: E402  (the F9 and F10 case tables)

CACHE = "/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions"
RUST_WORKER_MANIFEST = os.path.join(SPIKE, "rust_worker", "Cargo.toml")
RUST_TARGET_DIR = "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-rust-worker-target"
NODE_TARBALL = "/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps/node/node-v24.24.0-linux-x64.tar.xz"
NODE_TARBALL_ENTRY = "node-v24.24.0-linux-x64/bin/node"
MODULES = ("wdomain.py", "wexec.py", "wiproto.py", "wserver.py", "cmdfiles.py", "gateway.py", "wjail.py",
           "gp-wlaunch", "wgitcheck.py")
# The guest ISO has no Git; these pinned packages (evidence/pins.json guest_packages) provide git for the
# checkout steps and git-http-backend for the double. wsupervisor verifies and unpacks them.
GIT_PACKAGES = ("git-2.56.1-1-x86_64.pkg.tar.zst", "perl-error-0.17031-1-any.pkg.tar.zst",
                "perl-mailtools-2.22-3-any.pkg.tar.zst", "perl-timedate-2.36-1-any.pkg.tar.zst",
                "zlib-ng-2.3.3-1-x86_64.pkg.tar.zst")
WORKER_ORIGIN = "http://127.0.0.1:8081/"
WORKLOAD_ORIGIN = "http://actions.localhost:8080/"
GIT_SECONDS = 120
# wsupervisor.HELPERS: the files the supervisor executes from its private copy of the seed.
HELPERS = ("gp-wenter", "gp-wlaunch")
HELPER_MODE = 0o755
DATA_MODE = 0o644


class SeedError(RuntimeError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_checked(source, target, digest=None):
    """Copy without following links; the copy must have the source's (or the pinned) digest."""
    if os.path.islink(source) or not os.path.isfile(source):
        raise SeedError(f"not a regular file: {os.path.basename(source)}")
    want = digest or sha256_file(source)
    if digest and sha256_file(source) != digest:
        raise SeedError(f"pin mismatch: {os.path.basename(source)}")
    shutil.copyfile(source, target, follow_symlinks=False)
    if sha256_file(target) != want:
        raise SeedError(f"copy differs: {os.path.basename(target)}")
    return want


def load(path):
    with open(path) as handle:
        return json.load(handle)


def node_pins(case):
    """{entry digest: label} for the launch server: exactly the node entries this case expects."""
    return {launch["entry_sha256"]: f"{launch['action']}:{launch['entry']}"
            for launch in case["expected"]["launches"] if launch["kind"] == "node"}


def fixture_env(case):
    """W12 only: the frozen probe script that receives the artifact runtime env (see wsupervisor.setup)."""
    if case["id"] != "W12":
        return None
    probe = [launch for launch in case["expected"]["launches"] if launch["kind"] == "shell"]
    return {"script_sha256": probe[-1]["script_sha256"]}


def git_packages():
    """{package file: sha256} for the Git packages, from the evidence pins."""
    pinned = load(os.path.join(SPIKE, "evidence", "pins.json"))["guest_packages"]["files"]
    return {name: pinned[name] for name in GIT_PACKAGES}


def checkout_check(case):
    """W02 (F9): when the supervisor reads the checkout, and the commit and tree it must find."""
    if case["id"] not in wvalidate.CHECKOUT_CASES:
        return None
    return {"after_launches": list(wvalidate.CHECKOUT_AFTER), "head": wvalidate.GIT_AFTER_CHECKOUT["HEAD"],
            "tree": wvalidate.GIT_AFTER_CHECKOUT["tree"], "index": wvalidate.checkout_index()}


def plan_document(case, cases, run_id, revision, compiled, budget, service_import_sha256=None):
    comp = case["compile"]
    plan = {"format": "worker-integration.plan.v1", "case": case["id"], "run_id": run_id,
            "authorization": cases["authorization"], "revision": revision, "budget": budget,
            "compiled": {k: compiled[k] for k in ("job_sha256", "spec_sha256", "run_backend", "job_backend",
                                                  "readable_jobs", "not_before", "expires")},
            "repository": f"fixture-owner/{comp['repo']}",
            "git_repos": [f"fixture-owner/{name}" for name in case.get("git_repos") or []],
            "worker_origin": WORKER_ORIGIN, "workload_origin": WORKLOAD_ORIGIN, "pins": node_pins(case),
            "export_service_state": bool(case.get("exports_service_state")),
            "service_import": service_import_sha256, "cancel": case.get("cancel"),
            "shim_fault": (case.get("fault") or {}).get("client_suppress_launch"),
            "fixture_env": fixture_env(case), "git_packages": git_packages(),
            # W11: the first launch's result is withheld once, so the client must replay it.
            "drop_result": 1 if (case.get("fault") or {}).get("client_suppress_launch") else None,
            "checkout_check": checkout_check(case),
            "cache_absent_paths": list(wvalidate.CACHE_PATHS) if case["id"] in wvalidate.CACHE_CASES else []}
    return plan


def build_gp_wenter(target, scratch):
    subprocess.run(["gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror", "-o", target,
                    os.path.join(HERE, "gp-wenter.c")], check=True, capture_output=True, timeout=120,
                   env={"PATH": "/usr/bin", "TMPDIR": scratch})
    return sha256_file(target)


def build_rust_worker_binary(scratch, manifest=RUST_WORKER_MANIFEST, target_dir=RUST_TARGET_DIR):
    """Build the MIT-licensed Rust Worker replacement completely offline."""
    env = {"PATH": "/usr/bin", "TMPDIR": scratch, "CARGO_TARGET_DIR": target_dir,
           "CARGO_BUILD_JOBS": "4", "HOME": os.path.expanduser("~")}
    subprocess.run(["/usr/bin/cargo", "build", "--release", "--offline", "--manifest-path", manifest],
                   check=True, capture_output=True, timeout=300, env=env)
    binary = os.path.join(target_dir, "release", "gp-worker")
    if not os.path.isfile(binary):
        raise SeedError(f"rust worker binary missing after build: {binary}")
    return binary, sha256_file(binary)


def build_rust_runner_archive(target, scratch, pins, build_rust=build_rust_worker_binary,
                              node_tarball=NODE_TARBALL):
    """Package bin/Runner.Worker (Rust) + externals/node24/bin/node (pinned Node 24) with zero .NET files."""
    if os.path.islink(node_tarball) or not os.path.isfile(node_tarball):
        raise SeedError("pinned node tarball missing")
    node_tarball_sha = sha256_file(node_tarball)
    if node_tarball_sha != pins["node"]["sha256"]:
        raise SeedError("node tarball digest mismatch")
    rust_bin, rust_sha = build_rust(scratch)
    node_extract = os.path.join(scratch, "node-extract")
    os.makedirs(node_extract, exist_ok=True)
    subprocess.run(["/usr/bin/tar", "-xJf", node_tarball, "-C", node_extract, NODE_TARBALL_ENTRY],
                   check=True, capture_output=True, timeout=120, env={"PATH": "/usr/bin", "TMPDIR": scratch})
    node_bin = os.path.join(node_extract, NODE_TARBALL_ENTRY)
    if os.path.islink(node_bin) or not os.path.isfile(node_bin):
        raise SeedError("extracted node binary missing")
    node_bin_sha = sha256_file(node_bin)
    with tarfile.open(target, "w:gz", compresslevel=1) as archive:
        for src, arcname in ((rust_bin, "bin/Runner.Worker"), (node_bin, "externals/node24/bin/node")):
            info = archive.gettarinfo(src, arcname=arcname)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = 0o755
            with open(src, "rb") as handle:
                archive.addfile(info, handle)
    return {"runner.tar.gz": sha256_file(target), "rust_worker_sha256": rust_sha,
            "node_tarball_sha256": node_tarball_sha, "node_bin_sha256": node_bin_sha}


def stage_harness(seed, scratch, build_wenter=build_gp_wenter):
    """Copy the supervisor and guest modules, compile gp-wenter, and set the helpers' modes.

    copyfile creates files with the umask's mode (0644), and xorriso's -r
    then keeps execute only where some execute bit is set, so a helper that
    is not made executable here reaches the guest as 0444 and private_seed
    refuses it. Returns {seed name: sha256}.
    """
    facts = {"gp-wenter": build_wenter(os.path.join(seed, "gp-wenter"), scratch)}
    copy_checked(os.path.join(HERE, "wsupervisor.py"), os.path.join(seed, "supervisor.py"))
    facts["supervisor.py"] = sha256_file(os.path.join(seed, "supervisor.py"))
    for name in MODULES:
        facts[name] = copy_checked(os.path.join(HERE, name), os.path.join(seed, name))
    for name in os.listdir(seed):
        path = os.path.join(seed, name)
        if os.path.isfile(path) and not os.path.islink(path):
            os.chmod(path, HELPER_MODE if name in HELPERS else DATA_MODE)
    for helper in HELPERS:
        mode = os.lstat(os.path.join(seed, helper)).st_mode & 0o7777
        if mode != HELPER_MODE:
            raise SeedError(f"{helper} has mode {mode:o}, not {HELPER_MODE:o}")
    return facts


def action_archives(seed, manifest, cache=CACHE):
    """git archive of each pinned action commit; the mirror's commit tree must equal the manifest tree."""
    facts = {}
    for pin_id, pin in sorted(manifest["action_pins"].items()):
        commit, owner_repo = pin["commit"], pin["repository"].split("github.com/")[1]
        git_dir = os.path.join(cache, "pins", f"{commit}.git")
        env = {"PATH": "/usr/bin", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        tree = subprocess.run(["git", "--git-dir", git_dir, "rev-parse", f"{commit}^{{tree}}"], check=True,
                              capture_output=True, timeout=GIT_SECONDS, env=env).stdout.decode().strip()
        if tree != pin["tree"]:
            raise SeedError(f"action tree mismatch: {pin_id}")
        target_dir = os.path.join(seed, "actions", owner_repo)
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, f"{commit}.tar.gz")
        prefix = f"{owner_repo.replace('/', '-')}-{commit[:7]}/"
        with open(target, "xb") as handle:
            subprocess.run(["git", "--git-dir", git_dir, "archive", "--format=tar.gz", f"--prefix={prefix}", commit],
                           stdout=handle, check=True, timeout=GIT_SECONDS, env=env)
        facts[pin_id] = {"commit": commit, "tree": tree, "archive_sha256": sha256_file(target)}
    return facts


def build(case_id, seed, scratch, run_id, revision, run_key, gateway_key, compiled, compile_dir,
          service_import=None):
    """Populate seed (an empty directory). Returns the facts for the host record."""
    import verify_fixtures
    cases = wtrial.load_cases()
    case = dict(cases["cases"][case_id], id=case_id)
    pins = load(os.path.join(HERE, "frozen", "pins.json"))
    budget = wbudget.effective()
    if compiled.get("case") != case_id or compiled.get("admitted") is not True:
        raise SeedError("compiled record is not an admitted compile of this case")
    facts = {"inputs": {}}
    trial = wtrial.active()
    if trial.get("worker") == "rust":
        facts["inputs"].update(build_rust_runner_archive(os.path.join(seed, "runner.tar.gz"), scratch, pins))
    else:
        worker = pins["worker"]["distribution"]
        facts["inputs"]["runner.tar.gz"] = copy_checked(worker["location"], os.path.join(seed, "runner.tar.gz"),
                                                        worker["sha256"])
    facts["inputs"].update(stage_harness(seed, scratch))
    reused = pins["reused_read_only"]
    facts["inputs"]["records.py"] = copy_checked(os.path.join(HARNESS, "confined", "records.py"),
                                                 os.path.join(seed, "records.py"),
                                                 reused["harness/confined/records.py"])
    facts["inputs"]["double.mjs"] = copy_checked(os.path.join(HARNESS, "guest", "double.mjs"),
                                                 os.path.join(seed, "double.mjs"),
                                                 reused.get("harness/guest/double.mjs"))
    facts["inputs"]["job.json"] = copy_checked(os.path.join(compile_dir, "job.json"),
                                               os.path.join(seed, "job.json"), compiled["job_sha256"])
    os.makedirs(os.path.join(seed, "packages"))
    for name, digest in git_packages().items():
        facts["inputs"][f"packages/{name}"] = copy_checked(os.path.join(CACHE, "packages", name),
                                                           os.path.join(seed, "packages", name), digest)
    manifest_path = os.path.join(ACTIONS_DIR, "compatibility", "manifest.json")
    if sha256_file(manifest_path) != pins["actions"]["manifest_sha256"]:
        raise SeedError("action manifest digest differs from the pins")
    facts["actions"] = action_archives(seed, load(manifest_path))
    facts["git"] = {}
    for name in case.get("git_repos") or []:
        os.makedirs(os.path.join(seed, "git", "fixture-owner"), exist_ok=True)
        facts["git"][name] = verify_fixtures.build_companion(
            name, os.path.join(seed, "git", "fixture-owner", f"{name}.git"))
    import_sha = None
    if case.get("imports_service_state"):
        if service_import is None:
            raise SeedError("importing case without the source export")
        path, import_sha = service_import
        copy_checked(path, os.path.join(seed, "service-import.tar"), import_sha)
    plan = plan_document(case, cases, run_id, revision, compiled, budget, import_sha)
    if plan["fixture_env"]:
        plan["fixture_token"] = gateway.mint_token(gateway_key, compiled["run_backend"], compiled["job_backend"],
                                                   compiled["not_before"], compiled["expires"])
    with open(os.path.join(seed, "plan.json"), "x") as handle:
        json.dump(plan, handle, indent=1, sort_keys=True)
    for name, key in (("run.key", run_key), ("gateway.key", gateway_key)):
        fd = os.open(os.path.join(seed, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(key.hex() + "\n")
    facts["plan_sha256"] = sha256_file(os.path.join(seed, "plan.json"))
    return facts
