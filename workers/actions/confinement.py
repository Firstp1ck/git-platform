"""Linux confinement, measured rootfs digest, cgroup v2 verification, and fail-closed teardown."""

import hashlib
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

BWRAP_BIN = "/usr/bin/bwrap"
SYSTEMD_RUN_BIN = "/usr/bin/systemd-run"
SYSTEMCTL_BIN = "/usr/bin/systemctl"
MAX_STEP_OUTPUT_BYTES = 512 * 1024
MAX_CMD_FILE_BYTES = 64 * 1024
MAX_TMPFS_BYTES = 256 * 1024 * 1024

HOST_ROOTFS_MEASURE_PATHS = (
    "/bin/sh",
    "/usr/bin/bash",
    "/usr/bin/env",
    "/usr/bin/bwrap",
    "/etc/os-release",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
)


class ConfinementError(RuntimeError):
    """Raised when required Linux isolation, rootfs measurement, or limits cannot be verified."""


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def measure_rootfs_digest(rootfs_dir=None):
    """Return a real `sha256:<64-hex>` digest measured from the executed filesystem.

    When `rootfs_dir` is given, hashes a canonical manifest of every entry in
    that immutable rootfs tree without following symlinks outside it.
    Otherwise, hashes the actual read-only system binaries and loader metadata
    mounted into the sandbox.
    """
    h = hashlib.sha256()
    if rootfs_dir is not None:
        root = Path(rootfs_dir)
        if not root.is_dir() or root.is_symlink():
            raise ConfinementError(f"rootfs_dir must be a real directory: {rootfs_dir}")
        h.update(b"rootfs_dir:v1\n")
        entries = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir != ".":
                entries.append(("D", rel_dir, dirpath))
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, root)
                entries.append(("E", rel, full))
            for name in list(dirnames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    rel = os.path.relpath(full, root)
                    entries.append(("E", rel, full))
                    dirnames.remove(name)
        entries.sort(key=lambda item: item[1])
        for kind, rel, full in entries:
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                h.update(f"L\0{rel}\0{target}\n".encode("utf-8"))
            elif stat.S_ISREG(st.st_mode):
                digest = _sha256_file(full)
                h.update(f"F\0{rel}\0{st.st_mode & 0o7777:o}\0{digest}\n".encode("utf-8"))
            elif stat.S_ISDIR(st.st_mode):
                h.update(f"D\0{rel}\0{st.st_mode & 0o7777:o}\n".encode("utf-8"))
        return f"sha256:{h.hexdigest()}"

    h.update(b"host_ro_tree:v1\n")
    measured = 0
    for raw_path in HOST_ROOTFS_MEASURE_PATHS:
        if not os.path.lexists(raw_path):
            continue
        lst = os.lstat(raw_path)
        if stat.S_ISLNK(lst.st_mode):
            target = os.readlink(raw_path)
            h.update(f"L\0{raw_path}\0{target}\n".encode("utf-8"))
        real = os.path.realpath(raw_path)
        if os.path.isfile(real):
            st = os.stat(real)
            digest = _sha256_file(real)
            h.update(f"F\0{raw_path}\0{real}\0{st.st_mode & 0o7777:o}\0{digest}\n".encode("utf-8"))
            measured += 1
    if measured == 0:
        raise ConfinementError("Unable to measure any executable rootfs files.")
    return f"sha256:{h.hexdigest()}"


def _bwrap_rootfs_args(rootfs_dir=None):
    """Bind read-only rootfs cleanly for either an explicit rootfs_dir or host system trees."""
    if rootfs_dir is not None:
        return ["--ro-bind", str(rootfs_dir), "/"]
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


def _dir_bytes_nofollow(root_path):
    """Measure regular-file bytes beneath `root_path` without following any symlink."""
    total = 0
    stack = [str(root_path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return total


def _safe_ensure_subdir(root_path, rel_path):
    """Create and verify a workspace subdirectory without ever traversing symlinks."""
    if not isinstance(rel_path, str) or "\0" in rel_path or rel_path.startswith("/"):
        raise ConfinementError("Invalid working_directory.")
    parts = [p for p in rel_path.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ConfinementError("working_directory must stay inside workspace.")

    cur_fd = os.open(
        str(root_path),
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=cur_fd,
                )
            except OSError as exc:
                raise ConfinementError(
                    f"working_directory component {part!r} is a symlink or non-directory"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
    finally:
        os.close(cur_fd)
    return "/workspace/" + "/".join(parts) if parts else "/workspace"


def _safe_read_cmd_file(dir_path, filename, *, max_bytes=MAX_CMD_FILE_BYTES):
    """Read a command file safely via dir_fd + O_NOFOLLOW + regular single-link verification."""
    try:
        dir_fd = os.open(
            str(dir_path),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError:
        return ""
    try:
        try:
            fd = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=dir_fd,
            )
        except OSError:
            return ""
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return ""
            if st.st_nlink != 1:
                return ""
            if st.st_uid != os.geteuid():
                return ""
            chunks = []
            remaining = max_bytes
            while remaining > 0:
                chunk = os.read(fd, min(8192, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def _in_scope_verify_shell_snippet(memory_bytes, pids_max, fsize_blocks):
    """Shell pre-flight run inside the launched systemd scope before `exec bwrap`."""
    return (
        'set -eu; '
        'cg=$(sed -n "s/^0:://p" /proc/self/cgroup | head -n 1); '
        '[ -n "$cg" ] || { echo "confinement: missing cgroup v2 path" >&2; exit 126; }; '
        'cgdir="/sys/fs/cgroup$cg"; '
        'mem=$(cat "$cgdir/memory.max"); '
        'swap=$(cat "$cgdir/memory.swap.max"); '
        'pids=$(cat "$cgdir/pids.max"); '
        'cpu=$(cat "$cgdir/cpu.max"); '
        'io=$(cat "$cgdir/io.weight"); '
        f'[ "$mem" != "max" ] && [ "$mem" -le {int(memory_bytes)} ] || '
        '{ echo "confinement: memory.max not enforced ($mem)" >&2; exit 126; }; '
        '[ "$swap" = "0" ] || { echo "confinement: swap not zero ($swap)" >&2; exit 126; }; '
        f'[ "$pids" != "max" ] && [ "$pids" -le {int(pids_max)} ] || '
        '{ echo "confinement: pids.max not enforced ($pids)" >&2; exit 126; }; '
        'case "$cpu" in max*) echo "confinement: cpu.max unbounded ($cpu)" >&2; exit 126;; esac; '
        '[ -n "$io" ] || { echo "confinement: io.weight unavailable" >&2; exit 126; }; '
        f'ulimit -f {int(fsize_blocks)}; '
        'exec "$@"'
    )


def probe_enforcement(
    *,
    vcpus=2,
    memory_mib=4096,
    pids_max=512,
    scratch_mib=16384,
    rootfs_dir=None,
    require_network_deny=True,
):
    """Verify bwrap namespace isolation, bounded tmpfs scratch, network denial, and cgroup v2 limits.

    Refuses to report enforced limits unless actual kernel isolation and
    in-scope effective cgroup v2 limits (memory, zero swap, pids, cpu, io)
    are verified directly inside a live scope.
    """
    for binary, label in (
        (BWRAP_BIN, "bubblewrap"),
        (SYSTEMD_RUN_BIN, "systemd-run"),
        (SYSTEMCTL_BIN, "systemctl"),
    ):
        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
            raise ConfinementError(f"{label} ({binary}) is not installed")

    scratch_mib = max(1, int(scratch_mib))
    tmpfs_bytes = min(scratch_mib * 1024 * 1024, 64 * 1024 * 1024)

    # Verify bwrap --unshare-all denies network routing tables and enforces bounded tmpfs /tmp.
    bwrap_cmd = [
        BWRAP_BIN,
        *_bwrap_rootfs_args(rootfs_dir=rootfs_dir),
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(tmpfs_bytes),
        "--tmpfs",
        "/tmp",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "/bin/sh",
        "-c",
        'printf "routes=%s\\n" "$(wc -l < /proc/net/route)"; stat -f -c "tmpfs=%T %b %S" /tmp',
    ]
    probe = subprocess.run(bwrap_cmd, capture_output=True, text=True, timeout=10)
    if probe.returncode != 0:
        raise ConfinementError(f"bwrap isolation probe failed: {probe.stderr.strip()}")

    probe_kv = dict(
        line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line
    )
    route_lines = int((probe_kv.get("routes") or "99").strip())
    network_deny = route_lines <= 1
    if require_network_deny and not network_deny:
        raise ConfinementError("network namespace probe still exposed host routes")

    tmpfs_info = (probe_kv.get("tmpfs") or "").split()
    scratch_enforced = False
    if len(tmpfs_info) == 3 and tmpfs_info[0] == "tmpfs":
        try:
            blocks = int(tmpfs_info[1])
            bsize = int(tmpfs_info[2])
            if 0 < blocks * bsize <= tmpfs_bytes + 4096:
                scratch_enforced = True
        except ValueError:
            scratch_enforced = False
    if not scratch_enforced:
        raise ConfinementError(f"bounded tmpfs scratch probe failed: {probe.stdout.strip()}")

    # Verify systemd --user cgroup v2 scope effective limits inside the live scope.
    probe_mem_mib = min(max(64, int(memory_mib)), 256)
    probe_pids = min(max(16, int(pids_max)), 64)
    probe_vcpus = max(1, int(vcpus))
    expected_mem_bytes = probe_mem_mib * 1024 * 1024

    scope_probe = subprocess.run(
        [
            SYSTEMD_RUN_BIN,
            "--user",
            "--scope",
            "--quiet",
            "-p",
            f"MemoryMax={probe_mem_mib}M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            f"TasksMax={probe_pids}",
            "-p",
            f"CPUQuota={probe_vcpus * 100}%",
            "-p",
            "IOWeight=100",
            "/bin/sh",
            "-c",
            (
                'cg=$(sed -n "s/^0:://p" /proc/self/cgroup | head -n 1); '
                'echo "cg=$cg"; '
                'for f in memory.max memory.swap.max pids.max cpu.max io.weight; do '
                'echo "$f=$(cat /sys/fs/cgroup$cg/$f 2>/dev/null || echo MISSING)"; '
                'done'
            ),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if scope_probe.returncode != 0:
        raise ConfinementError(
            f"systemd-run cgroup v2 probe failed: {scope_probe.stderr.strip()}"
        )
    kv = dict(
        line.split("=", 1) for line in scope_probe.stdout.splitlines() if "=" in line
    )
    cg_path = (kv.get("cg") or "").strip()
    if not cg_path.startswith("/"):
        raise ConfinementError(f"cgroup v2 unified path missing: {scope_probe.stdout.strip()}")

    try:
        eff_mem = int(kv.get("memory.max", ""))
        eff_swap = int(kv.get("memory.swap.max", ""))
        eff_pids = int(kv.get("pids.max", ""))
    except ValueError as exc:
        raise ConfinementError(
            f"cgroup v2 numeric limits not enforced: {scope_probe.stdout.strip()}"
        ) from exc

    cpu_max = (kv.get("cpu.max") or "").strip()
    io_weight = (kv.get("io.weight") or "").strip()
    if eff_mem <= 0 or eff_mem > expected_mem_bytes:
        raise ConfinementError(f"memory.max not bounded as requested ({eff_mem} > {expected_mem_bytes})")
    if eff_swap != 0:
        raise ConfinementError(f"memory.swap.max is not zero ({eff_swap})")
    if eff_pids <= 0 or eff_pids > probe_pids:
        raise ConfinementError(f"pids.max not bounded as requested ({eff_pids} > {probe_pids})")
    if not cpu_max or cpu_max == "MISSING" or cpu_max.startswith("max"):
        raise ConfinementError(f"cpu.max quota not enforced ({cpu_max})")
    if not io_weight or io_weight == "MISSING":
        raise ConfinementError("cgroup v2 io controller not delegated/enforced")

    return {
        "cgroup_v2": True,
        "swap_zero": True,
        "io_controller": True,
        "scratch_enforced": True,
        "effective_limits_verified": True,
        "network_deny": network_deny,
        "pids_max": int(pids_max),
        "memory_mib": int(memory_mib),
        "scratch_mib": int(scratch_mib),
        "vcpus": int(vcpus),
    }


class IsolatedJobWorkspace:
    """Disposable per-job writable workspace shared only across steps of one job.

    Each step runs in a fresh systemd-run cgroup v2 scope + bwrap --unshare-all
    sandbox with read-only mounted step script, symlink-safe command files,
    bounded tmpfs + workspace scratch enforcement, in-scope effective cgroup
    verification, no host home, no database, no supervisor token, and denied network.
    """

    def __init__(self, scratch_root, claim_id, scope_id, limits, *, rootfs_dir=None):
        self.scratch_root = Path(scratch_root)
        self.scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.claim_id = claim_id
        self.scope_id = scope_id
        self.limits = dict(limits or {})
        self.rootfs_dir = rootfs_dir
        self.base_dir = Path(
            tempfile.mkdtemp(prefix=f"gp-job-{claim_id[:12]}-", dir=self.scratch_root)
        )
        os.chmod(self.base_dir, 0o700)
        self.workspace_dir = self.base_dir / "workspace"
        self.workspace_dir.mkdir(mode=0o700)
        self.cmd_root = self.base_dir / "cmd"
        self.cmd_root.mkdir(mode=0o700)
        self.script_root = self.base_dir / "scripts"
        self.script_root.mkdir(mode=0o700)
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
            try:
                subprocess.run(
                    [SYSTEMCTL_BIN, "--user", "stop", unit],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass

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
        cmd_names = (
            ("GITHUB_ENV", "env"),
            ("GITHUB_OUTPUT", "output"),
            ("GITHUB_PATH", "path"),
            ("GITHUB_STEP_SUMMARY", "summary"),
        )
        for _key, filename in cmd_names:
            fp = step_cmd_dir / filename
            fp.write_text("", encoding="utf-8")
            os.chmod(fp, 0o600)

        # Mount step script in a dedicated read-only directory separate from writable /gp-cmd.
        step_script_dir = self.script_root / f"step-{ordinal}"
        step_script_dir.mkdir(mode=0o700, exist_ok=True)
        script_file = step_script_dir / "run.sh"
        script_file.write_text(script, encoding="utf-8")
        os.chmod(script_file, 0o400)

        workdir = "/workspace"
        if working_directory:
            try:
                workdir = _safe_ensure_subdir(self.workspace_dir, working_directory)
            except ConfinementError as exc:
                return 126, None, f"confinement error: {exc}\n", {}, False

        vcpus = max(1, int(self.limits.get("vcpus", 2)))
        memory_mib = max(64, int(self.limits.get("memory_mib", 4096)))
        pids_max = max(16, int(self.limits.get("pids_max", 512)))
        scratch_mib = max(1, int(self.limits.get("scratch_mib", 16384)))
        scratch_bytes = scratch_mib * 1024 * 1024
        tmpfs_bytes = min(scratch_bytes, MAX_TMPFS_BYTES)
        fsize_blocks = max(1, scratch_bytes // 512)

        unit = self._step_unit_name(ordinal)
        self._units_launched.append(unit)

        shell_argv = ["/usr/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "/gp-script/run.sh"]
        if shell == "sh":
            shell_argv = ["/bin/sh", "-e", "/gp-script/run.sh"]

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
            *_bwrap_rootfs_args(rootfs_dir=self.rootfs_dir),
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--size",
            str(tmpfs_bytes),
            "--tmpfs",
            "/tmp",
            "--bind",
            str(self.workspace_dir),
            "/workspace",
            "--bind",
            str(step_cmd_dir),
            "/gp-cmd",
            "--ro-bind",
            str(step_script_dir),
            "/gp-script",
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

        verify_snippet = _in_scope_verify_shell_snippet(
            memory_mib * 1024 * 1024, pids_max, fsize_blocks
        )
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
            "-p",
            "IOWeight=100",
            "/bin/sh",
            "-c",
            verify_snippet,
            "gp-verify",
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
        scratch_exceeded = False
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        last_size_check = 0.0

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

        def _terminate_step():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                subprocess.run(
                    [SYSTEMCTL_BIN, "--user", "stop", unit],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

        try:
            while proc.poll() is None:
                now_mono = time.monotonic()
                if self._cancelled.is_set() or now_mono >= deadline:
                    if not self._cancelled.is_set():
                        timed_out = True
                    _terminate_step()
                    break
                if now_mono - last_size_check >= 0.15:
                    last_size_check = now_mono
                    used_bytes = _dir_bytes_nofollow(self.workspace_dir) + _dir_bytes_nofollow(
                        step_cmd_dir
                    )
                    if used_bytes > scratch_bytes:
                        scratch_exceeded = True
                        _terminate_step()
                        break
                time.sleep(0.05)
        finally:
            reader.join(timeout=2)
            with self._lock:
                self._active_proc = None
                self._active_unit = None

        # Post-step workspace size check catches bursts faster than the 150ms poll interval.
        if not scratch_exceeded:
            used_bytes = _dir_bytes_nofollow(self.workspace_dir) + _dir_bytes_nofollow(step_cmd_dir)
            if used_bytes > scratch_bytes:
                scratch_exceeded = True

        rc = proc.returncode
        exit_code = rc if (rc is not None and rc >= 0) else None
        signal_num = (-rc) if (rc is not None and rc < 0) else None
        if timed_out:
            exit_code = 124
        elif scratch_exceeded:
            exit_code = 125
        out_text = buf.decode("utf-8", errors="replace")
        if truncated:
            out_text += "\n[step output truncated]\n"
        if scratch_exceeded:
            out_text += "\n[step terminated: scratch storage limit exceeded]\n"

        parsed_files = {
            key: _safe_read_cmd_file(step_cmd_dir, filename)
            for key, filename in cmd_names
        }
        return exit_code, signal_num, out_text, parsed_files, self._cancelled.is_set()

    def teardown(self, *, timeout_seconds=60):
        """Stop all launched step scopes, remove workspace, and fail-closed on verification errors."""
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        residual = 0
        unverified = False

        for unit in self._units_launched:
            remaining = max(0.5, deadline - time.monotonic())
            if time.monotonic() >= deadline:
                unverified = True
                break
            try:
                stop_res = subprocess.run(
                    [SYSTEMCTL_BIN, "--user", "stop", unit],
                    capture_output=True,
                    text=True,
                    timeout=min(5.0, remaining),
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                unverified = True
                continue
            # `systemctl stop` may return non-zero (5) if transient unit already unloaded; verify via `show`.
            _ = stop_res
            remaining = max(0.5, deadline - time.monotonic())
            try:
                check = subprocess.run(
                    [
                        SYSTEMCTL_BIN,
                        "--user",
                        "show",
                        "--property=LoadState,ActiveState,SubState,ControlGroup",
                        unit,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=min(5.0, remaining),
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                unverified = True
                continue

            if check.returncode != 0:
                unverified = True
                continue
            props = dict(
                line.split("=", 1) for line in check.stdout.splitlines() if "=" in line
            )
            if "LoadState" not in props or "ActiveState" not in props:
                unverified = True
                continue

            load_state = props.get("LoadState", "")
            active_state = props.get("ActiveState", "")
            if load_state != "not-found" and active_state not in ("inactive", "failed"):
                residual += 1

            cg = (props.get("ControlGroup") or "").strip()
            if cg.startswith("/"):
                procs_file = Path("/sys/fs/cgroup") / cg.lstrip("/") / "cgroup.procs"
                if procs_file.exists():
                    try:
                        pids = [
                            line.strip()
                            for line in procs_file.read_text(encoding="utf-8").splitlines()
                            if line.strip()
                        ]
                        residual += len(pids)
                    except OSError:
                        unverified = True

        def _force_writable(func, path, _exc):
            if not os.path.islink(path):
                try:
                    os.chmod(path, 0o700)
                except OSError:
                    pass
                parent = os.path.dirname(path)
                if parent and os.path.abspath(parent).startswith(os.path.abspath(str(self.base_dir))):
                    try:
                        os.chmod(parent, 0o700)
                    except OSError:
                        pass
            func(path)

        workspace_removed = False
        try:
            if self.base_dir.exists():
                shutil.rmtree(self.base_dir, onexc=_force_writable)
            workspace_removed = not self.base_dir.exists()
        except OSError:
            workspace_removed = False

        return {
            "scope_id": self.scope_id,
            "workspace_removed": workspace_removed,
            "scope_stopped": (not unverified) and (residual == 0),
            "residual_processes": -1 if unverified else residual,
            "units_checked": len(self._units_launched),
        }
