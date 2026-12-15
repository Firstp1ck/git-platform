"""Linux confinement, cgroup v2 verification, network denial, and teardown proof."""

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

BWRAP_BIN = "/usr/bin/bwrap"
SYSTEMD_RUN_BIN = "/usr/bin/systemd-run"
SYSTEMCTL_BIN = "/usr/bin/systemctl"
MAX_STEP_OUTPUT_BYTES = 512 * 1024


class ConfinementError(RuntimeError):
    """Raised when required Linux isolation or resource limits cannot be verified."""


def _bwrap_rootfs_args():
    """Bind read-only system trees cleanly on both merged-/usr (Arch) and split-/usr (Debian)."""
    args = []
    if Path("/usr").is_dir():
        args.extend(["--ro-bind", "/usr", "/usr"])
    for name in ("bin", "sbin", "lib", "lib64"):
        p = Path("/") / name
        if p.is_symlink():
            args.extend(["--symlink", os.readlink(p), str(p)])
        elif p.is_dir():
            args.extend(["--ro-bind", str(p), str(p)])
    for etc_entry in ("/etc/alternatives", "/etc/ld.so.cache", "/etc/ld.so.conf"):
        if os.path.exists(etc_entry):
            args.extend(["--ro-bind", etc_entry, etc_entry])
    return args


def probe_enforcement(*, vcpus=2, memory_mib=4096, pids_max=512, require_network_deny=True):
    """Verify bwrap namespace isolation, kernel network denial, and systemd cgroup v2 limits.

    Refuses to report enforced limits unless actual kernel isolation succeeds.
    """
    if not (os.path.isfile(BWRAP_BIN) and os.access(BWRAP_BIN, os.X_OK)):
        raise ConfinementError("bubblewrap (/usr/bin/bwrap) is not installed")
    if not (os.path.isfile(SYSTEMD_RUN_BIN) and os.access(SYSTEMD_RUN_BIN, os.X_OK)):
        raise ConfinementError("systemd-run (/usr/bin/systemd-run) is not installed")

    # Verify bwrap --unshare-all denies network routing tables cleanly.
    bwrap_cmd = [
        BWRAP_BIN,
        *_bwrap_rootfs_args(),
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "/bin/sh",
        "-c",
        "wc -l < /proc/net/route",
    ]
    probe = subprocess.run(bwrap_cmd, capture_output=True, text=True, timeout=10)
    if probe.returncode != 0:
        raise ConfinementError(f"bwrap isolation probe failed: {probe.stderr.strip()}")
    # Only the header line (1 line) should exist in /proc/net/route when --unshare-net is active.
    route_lines = int(probe.stdout.strip() or "0")
    network_deny = route_lines <= 1
    if require_network_deny and not network_deny:
        raise ConfinementError("network namespace probe still exposed host routes")

    # Verify systemd --user cgroup v2 scope accepts MemoryMax, MemorySwapMax=0, TasksMax, CPUQuota.
    scope_probe = subprocess.run(
        [
            SYSTEMD_RUN_BIN,
            "--user",
            "--scope",
            "--quiet",
            f"-p",
            f"MemoryMax={min(memory_mib, 256)}M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            f"TasksMax={min(pids_max, 64)}",
            "-p",
            f"CPUQuota={max(1, int(vcpus)) * 100}%",
            "/bin/sh",
            "-c",
            "cat /proc/self/cgroup",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if scope_probe.returncode != 0 or not scope_probe.stdout.strip().startswith("0::/"):
        raise ConfinementError(
            f"systemd-run cgroup v2 probe failed: {scope_probe.stderr.strip()}"
        )

    return {
        "cgroup_v2": True,
        "swap_zero": True,
        "network_deny": network_deny,
        "pids_max": int(pids_max),
        "memory_mib": int(memory_mib),
        "vcpus": int(vcpus),
    }


class IsolatedJobWorkspace:
    """Disposable per-job writable workspace shared only across steps of one job.

    Each step runs in a fresh systemd-run cgroup v2 scope + bwrap --unshare-all
    sandbox with no host home, no database, no supervisor token, and denied network.
    """

    def __init__(self, scratch_root, claim_id, scope_id, limits):
        self.scratch_root = Path(scratch_root)
        self.scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.claim_id = claim_id
        self.scope_id = scope_id
        self.limits = dict(limits or {})
        self.base_dir = Path(
            tempfile.mkdtemp(prefix=f"gp-job-{claim_id[:12]}-", dir=self.scratch_root)
        )
        os.chmod(self.base_dir, 0o700)
        self.workspace_dir = self.base_dir / "workspace"
        self.workspace_dir.mkdir(mode=0o700)
        self.cmd_root = self.base_dir / "cmd"
        self.cmd_root.mkdir(mode=0o700)
        self._active_proc = None
        self._active_unit = None
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._units_launched = []

    def request_cancel(self):
        self._cancelled.set()
        with self._lock:
            proc = self._active_proc
            unit = self._active_unit
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
        if unit:
            subprocess.run(
                [SYSTEMCTL_BIN, "--user", "stop", unit],
                capture_output=True,
                timeout=5,
                check=False,
            )

    def _step_unit_name(self, ordinal):
        return f"gp-act-{self.claim_id[:16]}-s{ordinal}.scope"

    def run_shell_step(
        self,
        *,
        ordinal,
        shell,
        script,
        env,
        working_directory="",
        timeout_seconds=1800,
    ):
        """Execute one confined shell step and return (exit_code, signal_num, output, cmd_files, cancelled)."""
        if self._cancelled.is_set():
            return None, None, "", {}, True

        step_cmd_dir = self.cmd_root / f"step-{ordinal}"
        step_cmd_dir.mkdir(mode=0o700, exist_ok=True)
        cmd_files = {}
        for key, filename in (
            ("GITHUB_ENV", "env"),
            ("GITHUB_OUTPUT", "output"),
            ("GITHUB_PATH", "path"),
            ("GITHUB_STEP_SUMMARY", "summary"),
        ):
            fp = step_cmd_dir / filename
            fp.write_text("", encoding="utf-8")
            os.chmod(fp, 0o600)
            cmd_files[key] = fp

        script_file = step_cmd_dir / "run.sh"
        script_file.write_text(script, encoding="utf-8")
        os.chmod(script_file, 0o600)

        workdir = "/workspace"
        if working_directory:
            sub = self.workspace_dir / working_directory
            sub.mkdir(parents=True, exist_ok=True)
            workdir = f"/workspace/{working_directory}"

        vcpus = max(1, int(self.limits.get("vcpus", 2)))
        memory_mib = max(64, int(self.limits.get("memory_mib", 4096)))
        pids_max = max(16, int(self.limits.get("pids_max", 512)))
        unit = self._step_unit_name(ordinal)
        self._units_launched.append(unit)

        shell_argv = ["/usr/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "/gp-cmd/run.sh"]
        if shell == "sh":
            shell_argv = ["/bin/sh", "-e", "/gp-cmd/run.sh"]

        step_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            **env,
            "GITHUB_WORKSPACE": "/workspace",
            "GITHUB_ENV": "/gp-cmd/env",
            "GITHUB_OUTPUT": "/gp-cmd/output",
            "GITHUB_PATH": "/gp-cmd/path",
            "GITHUB_STEP_SUMMARY": "/gp-cmd/summary",
            "RUNNER_TEMP": "/tmp",
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
        }

        bwrap_cmd = [
            BWRAP_BIN,
            *_bwrap_rootfs_args(),
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--bind",
            str(self.workspace_dir),
            "/workspace",
            "--bind",
            str(step_cmd_dir),
            "/gp-cmd",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--chdir",
            workdir,
        ]
        for k, v in sorted(step_env.items()):
            bwrap_cmd.extend(["--setenv", k, str(v)])
        bwrap_cmd.extend(shell_argv)

        cmd = [
            SYSTEMD_RUN_BIN,
            "--user",
            "--scope",
            "--quiet",
            f"--unit={unit}",
            "-p",
            f"MemoryMax={memory_mib}M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            f"TasksMax={pids_max}",
            "-p",
            f"CPUQuota={vcpus * 100}%",
            *bwrap_cmd,
        ]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        with self._lock:
            self._active_proc = proc
            self._active_unit = unit

        buf = bytearray()
        truncated = False
        timed_out = False
        deadline = time.monotonic() + max(1, int(timeout_seconds))

        def _drain():
            nonlocal truncated
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                if len(buf) < MAX_STEP_OUTPUT_BYTES:
                    take = min(len(chunk), MAX_STEP_OUTPUT_BYTES - len(buf))
                    buf.extend(chunk[:take])
                    if take < len(chunk):
                        truncated = True
                else:
                    truncated = True

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()

        try:
            while proc.poll() is None:
                if self._cancelled.is_set() or time.monotonic() >= deadline:
                    if not self._cancelled.is_set():
                        timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                    subprocess.run(
                        [SYSTEMCTL_BIN, "--user", "stop", unit],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        proc.wait(timeout=3)
                    break
                time.sleep(0.05)
        finally:
            reader.join(timeout=2)
            with self._lock:
                self._active_proc = None
                self._active_unit = None

        rc = proc.returncode
        exit_code = rc if (rc is not None and rc >= 0) else None
        signal_num = (-rc) if (rc is not None and rc < 0) else None
        if timed_out:
            exit_code = 124
        out_text = buf.decode("utf-8", errors="replace")
        if truncated:
            out_text += "\n[step output truncated]\n"

        parsed_files = {
            k: fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else ""
            for k, fp in cmd_files.items()
        }
        return exit_code, signal_num, out_text, parsed_files, self._cancelled.is_set()

    def teardown(self):
        """Stop any remaining step scopes, remove workspace, and prove zero residual processes."""
        residual = 0
        for unit in self._units_launched:
            subprocess.run(
                [SYSTEMCTL_BIN, "--user", "stop", unit],
                capture_output=True,
                timeout=5,
                check=False,
            )
            check = subprocess.run(
                [SYSTEMCTL_BIN, "--user", "show", "--property=ActiveState,MainPID", unit],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            props = dict(
                line.split("=", 1) for line in check.stdout.splitlines() if "=" in line
            )
            if props.get("ActiveState") not in ("inactive", "failed", "", None):
                residual += 1

        if self.base_dir.exists():
            shutil.rmtree(self.base_dir, ignore_errors=False)

        workspace_removed = not self.base_dir.exists()
        return {
            "scope_id": self.scope_id,
            "workspace_removed": workspace_removed,
            "scope_stopped": residual == 0,
            "residual_processes": residual,
            "units_checked": len(self._units_launched),
        }
