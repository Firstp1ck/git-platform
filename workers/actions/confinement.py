"""Linux confinement, exact measured rootfs, kernel-bounded tmpfs workspace, and fail-closed teardown."""

import hashlib
import io
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

BWRAP_BIN = "/usr/bin/bwrap"
SYSTEMD_RUN_BIN = "/usr/bin/systemd-run"
SYSTEMCTL_BIN = "/usr/bin/systemctl"
UNSHARE_BIN = "/usr/bin/unshare"
NSENTER_BIN = "/usr/bin/nsenter"
LDD_BIN = "/usr/bin/ldd"

MAX_STEP_OUTPUT_BYTES = 512 * 1024
MAX_CMD_FILE_BYTES = 64 * 1024
# GITHUB_OUTPUT gets its own whole-file budget so a value can reach the parser's 64 KiB value limit
# with its framing and siblings intact. A larger file is discarded whole rather than cut, because a
# cut would clip a key or value without the parser's marker.
MAX_OUTPUT_FILE_BYTES = 128 * 1024
OUTPUT_FILE_OVERFLOW_DIAGNOSTIC = (
    f"\n[GITHUB_OUTPUT exceeded {MAX_OUTPUT_FILE_BYTES} bytes; this step's file outputs were discarded]\n"
)
MAX_TMPFS_BYTES = 256 * 1024 * 1024
CMD_TMPFS_BYTES = 1024 * 1024

DEFAULT_SHELL_BINARIES = (
    "/bin/sh",
    "/usr/bin/bash",
    "/usr/bin/env",
    "/usr/bin/test",
    "/usr/bin/cat",
    "/usr/bin/echo",
    "/usr/bin/printf",
    "/usr/bin/wc",
    "/usr/bin/dd",
    "/usr/bin/rm",
    "/usr/bin/ln",
    "/usr/bin/mkdir",
    "/usr/bin/touch",
    "/usr/bin/sleep",
    "/usr/bin/pwd",
    "/usr/bin/stat",
    "/usr/bin/head",
    "/usr/bin/tail",
    "/usr/bin/sed",
    "/usr/bin/grep",
    "/usr/bin/cut",
    "/usr/bin/tr",
    "/usr/bin/sort",
    "/usr/bin/uniq",
    "/usr/bin/cp",
    "/usr/bin/mv",
    "/usr/bin/chmod",
    "/usr/bin/ls",
    "/usr/bin/id",
    "/usr/bin/true",
    "/usr/bin/false",
    "/usr/bin/expr",
    "/usr/bin/basename",
    "/usr/bin/dirname",
    "/usr/bin/date",
    "/usr/bin/sha256sum",
    "/usr/bin/mktemp",
    "/usr/bin/uname",
    # JavaScript actions and checkout run inside the same sandbox as shell steps.
    "/usr/bin/node",
    "/usr/bin/git",
    "/usr/lib/git-core/git-remote-http",
)

# In-sandbox relay from a loopback TCP port to the job gateway's Unix socket. The sandbox has no
# network, so this is the only route out; the gateway itself enforces the egress policy.
_GATEWAY_RELAY_JS = r"""
const net = require("net");
const fs = require("fs");
const [port, sock, ready] = process.argv.slice(2);
const server = net.createServer((client) => {
  const upstream = net.connect(sock);
  const close = () => { client.destroy(); upstream.destroy(); };
  client.on("error", close); upstream.on("error", close);
  client.on("close", close); upstream.on("close", close);
  client.pipe(upstream); upstream.pipe(client);
});
server.listen(Number(port), "127.0.0.1", () => fs.writeFileSync(ready, ""));
"""

_GATEWAY_LAUNCH_SH = """/usr/bin/node /gp-script/relay.js "$GP_GATEWAY_PORT" /gp-script/gw/gateway.sock /tmp/.gp-relay-ready >/dev/null 2>&1 &
i=0
while [ ! -e /tmp/.gp-relay-ready ]; do
  i=$((i + 1))
  if [ "$i" -gt 200 ]; then
    echo "confinement error: job gateway relay did not start" >&2
    exit 125
  fi
  sleep 0.05
done
exec "$@"
"""

_LDD_PATH_RE = re.compile(r"(/\S+\.so[^\s]*)")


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


def _default_rootfs_mounts():
    """Return the exact sorted `{mount_path: real_source_path}` closure mounted when `rootfs_dir` is None.

    Every single file visible in the default sandbox rootfs comes exclusively
    from this closure so `measure_rootfs_digest(None)` hashes 100% of the
    executed filesystem and exposes zero unmeasured host binaries or libraries.
    """
    if not (os.path.isfile(LDD_BIN) and os.access(LDD_BIN, os.X_OK)):
        raise ConfinementError(f"ldd ({LDD_BIN}) is required to measure exact rootfs closure")

    present = [p for p in DEFAULT_SHELL_BINARIES if os.path.isfile(os.path.realpath(p))]
    if "/bin/sh" not in present or "/usr/bin/bash" not in present:
        raise ConfinementError("Required POSIX shell binaries (/bin/sh, /usr/bin/bash) are missing")

    ldd = subprocess.run([LDD_BIN, *present], capture_output=True, text=True, timeout=15, check=False)
    libs = set()
    for match in _LDD_PATH_RE.finditer(ldd.stdout):
        candidate = match.group(1)
        if os.path.isfile(os.path.realpath(candidate)):
            libs.add(candidate)

    mounts = {}
    for p in sorted(set(present) | libs):
        real = os.path.realpath(p)
        if os.path.isfile(real):
            mounts[p] = real
            mounts[real] = real
    if "/usr/bin/bash" in mounts and "/bin/bash" not in mounts:
        mounts["/bin/bash"] = mounts["/usr/bin/bash"]
    if "/bin/sh" in mounts and "/usr/bin/sh" not in mounts:
        mounts["/usr/bin/sh"] = mounts["/bin/sh"]
    return dict(sorted(mounts.items()))


def measure_rootfs_digest(rootfs_dir=None):
    """Return a real `sha256:<64-hex>` digest covering 100% of the executed sandbox rootfs.

    When `rootfs_dir` is given, hashes a canonical manifest of every entry in
    that immutable rootfs tree without following symlinks outside it.
    Otherwise, hashes every binary and shared library in the exact minimal
    closure mounted into the sandbox by `_bwrap_rootfs_args(None)`.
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
        for _kind, rel, full in entries:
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

    mounts = _default_rootfs_mounts()
    h.update(b"measured_closure:v1\n")
    digest_cache = {}
    for dst, src in mounts.items():
        st = os.stat(src)
        file_digest = digest_cache.get(src)
        if file_digest is None:
            file_digest = _sha256_file(src)
            digest_cache[src] = file_digest
        h.update(f"F\0{dst}\0{st.st_mode & 0o7777:o}\0{file_digest}\n".encode("utf-8"))
    return f"sha256:{h.hexdigest()}"


def _bwrap_rootfs_args(rootfs_dir=None):
    """Bind ONLY the exact measured rootfs tree or measured file closure into bwrap."""
    if rootfs_dir is not None:
        return ["--ro-bind", str(rootfs_dir), "/"]
    mounts = _default_rootfs_mounts()
    args = []
    for dst, src in mounts.items():
        args.extend(["--ro-bind", src, dst])
    return args


def _write_and_close(fd, data):
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except OSError:
        pass
    finally:
        os.close(fd)


def _in_scope_verify_shell_snippet(memory_bytes, pids_max, fsize_blocks):
    """Shell pre-flight run inside the launched systemd scope before `exec`ing the sandbox."""
    return (
        'set -eu; '
        'cg=$(sed -n "s/^0:://p" /proc/self/cgroup | head -n 1); '
        '[ -n "$cg" ] || { echo "confinement: missing cgroup v2 path" >&2; exit 126; }; '
        'cgdir="/sys/fs/cgroup$cg"; '
        'slicedir=$(dirname "$cgdir"); '
        'mem=$(cat "$cgdir/memory.max"); '
        'swap=$(cat "$cgdir/memory.swap.max"); '
        'smem=$(cat "$slicedir/memory.max"); '
        'sswap=$(cat "$slicedir/memory.swap.max"); '
        'pids=$(cat "$cgdir/pids.max"); '
        'cpu=$(cat "$cgdir/cpu.max"); '
        'io=$(cat "$cgdir/io.weight"); '
        f'[ "$mem" != "max" ] && [ "$mem" -le {int(memory_bytes)} ] || '
        '{ echo "confinement: memory.max not enforced ($mem)" >&2; exit 126; }; '
        '[ "$swap" = "0" ] || { echo "confinement: swap not zero ($swap)" >&2; exit 126; }; '
        f'[ "$smem" != "max" ] && [ "$smem" -le {int(memory_bytes)} ] || '
        '{ echo "confinement: job slice memory.max not enforced ($smem)" >&2; exit 126; }; '
        '[ "$sswap" = "0" ] || { echo "confinement: job slice swap not zero ($sswap)" >&2; exit 126; }; '
        f'[ "$pids" != "max" ] && [ "$pids" -le {int(pids_max)} ] || '
        '{ echo "confinement: pids.max not enforced ($pids)" >&2; exit 126; }; '
        'case "$cpu" in max*) echo "confinement: cpu.max unbounded ($cpu)" >&2; exit 126;; esac; '
        '[ -n "$io" ] || { echo "confinement: io.weight unavailable" >&2; exit 126; }; '
        f'ulimit -f {int(fsize_blocks)}; '
        'exec "$@"'
    )


_DELETE_TREE_PY = """
import os, shutil, sys
base = os.path.abspath(sys.argv[1])
def _force_writable(func, path, _exc):
    if not os.path.islink(path):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        parent = os.path.dirname(path)
        if parent and os.path.abspath(parent).startswith(base):
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
    func(path)
if os.path.exists(base):
    shutil.rmtree(base, onexc=_force_writable)
"""


_NS_PREPARE_STEP_PY = """
import os, sys
ws_root, cmd_root, step_name = sys.argv[1:4]
work_rel = sys.stdin.read()
cmd_dir = os.path.join(cmd_root, step_name)
os.makedirs(cmd_dir, mode=0o700, exist_ok=True)
os.chmod(cmd_dir, 0o700)
for fn in ("env", "output", "path", "summary", "state"):
    p = os.path.join(cmd_dir, fn)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("")
    os.chmod(p, 0o600)
if work_rel:
    if "\\0" in work_rel or work_rel.startswith("/"):
        sys.stderr.write("Invalid working_directory.\\n")
        sys.exit(2)
    parts = [p for p in work_rel.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        sys.stderr.write("working_directory must stay inside workspace.\\n")
        sys.exit(2)
    cur_fd = os.open(ws_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            except OSError:
                sys.stderr.write(f"working_directory component {part!r} is a symlink or non-directory\\n")
                sys.exit(2)
            os.close(cur_fd)
            cur_fd = nxt
    finally:
        os.close(cur_fd)
    print("/workspace/" + "/".join(parts) if parts else "/workspace")
else:
    print("/workspace")
"""


_NS_EXPORT_DIR_PY = """
import io, os, stat, sys, tarfile
ws_root, rel, max_files, max_bytes = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
parts = [p for p in rel.split("/") if p and p != "."]
if not parts or any(p == ".." for p in parts) or "\\0" in rel:
    sys.stderr.write("invalid action directory\\n"); sys.exit(2)
fd = os.open(ws_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
for part in parts:
    try:
        nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    except OSError:
        sys.stderr.write("action directory is missing, a symlink or not a directory\\n"); sys.exit(3)
    os.close(fd); fd = nxt
buf = io.BytesIO()
count = 0
total = 0
with tarfile.open(fileobj=buf, mode="w") as tf:
    def walk(dir_fd, prefix):
        global count, total
        for name in sorted(os.listdir(dir_fd)):
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            arc = prefix + name
            if stat.S_ISDIR(st.st_mode):
                info = tarfile.TarInfo(arc); info.type = tarfile.DIRTYPE; info.mode = 0o755
                tf.addfile(info)
                sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
                try:
                    walk(sub, arc + "/")
                finally:
                    os.close(sub)
            elif stat.S_ISREG(st.st_mode):
                count += 1; total += st.st_size
                if count > max_files or total > max_bytes:
                    sys.stderr.write("action directory exceeds file or byte limit\\n"); sys.exit(4)
                ffd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
                with os.fdopen(ffd, "rb") as fh:
                    data = fh.read(max_bytes + 1)
                info = tarfile.TarInfo(arc); info.size = len(data); info.mode = 0o755 if st.st_mode & 0o111 else 0o644
                tf.addfile(info, io.BytesIO(data))
            else:
                sys.stderr.write("action directory contains a symlink or special file\\n"); sys.exit(5)
    walk(fd, "")
sys.stdout.buffer.write(buf.getvalue())
"""


_NS_READ_FILE_PY = """
import os, stat, sys
ws_root, rel, max_bytes = sys.argv[1], sys.argv[2], int(sys.argv[3])
parts = [p for p in rel.split("/") if p and p != "."]
if not parts or any(p == ".." for p in parts) or "\\0" in rel:
    sys.exit(2)
fd = os.open(ws_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
try:
    for part in parts[:-1]:
        nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        os.close(fd); fd = nxt
    ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
except OSError:
    sys.exit(3)
if not stat.S_ISREG(os.fstat(ffd).st_mode):
    sys.exit(4)
sys.stdout.buffer.write(os.read(ffd, max_bytes))
"""


_NS_READ_CMD_FILES_PY = """
import json, os, stat, sys
cmd_dir = sys.argv[1]
max_bytes = int(sys.argv[2])
output_max_bytes = int(sys.argv[3])
names = (("GITHUB_ENV", "env"), ("GITHUB_OUTPUT", "output"), ("GITHUB_PATH", "path"), ("GITHUB_STEP_SUMMARY", "summary"), ("GITHUB_STATE", "state"))
out = {}
overflow = []
try:
    dir_fd = os.open(cmd_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
except OSError:
    print(json.dumps({k: "" for k, _ in names}))
    sys.exit(0)
try:
    euid = os.geteuid()
    for key, fn in names:
        val = ""
        try:
            fd = os.open(fn, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
        except OSError:
            out[key] = ""
            continue
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == euid:
                whole = key == "GITHUB_OUTPUT"
                limit = output_max_bytes if whole else max_bytes
                chunks = []
                rem = limit + 1 if whole else limit
                while rem > 0:
                    ch = os.read(fd, min(8192, rem))
                    if not ch:
                        break
                    chunks.append(ch)
                    rem -= len(ch)
                data = b"".join(chunks)
                if whole and len(data) > limit:
                    overflow.append(key)
                    data = b""
                val = data.decode("utf-8", errors="replace")
        finally:
            os.close(fd)
        out[key] = val
finally:
    os.close(dir_fd)
out["_overflow"] = overflow
print(json.dumps(out))
"""


def probe_enforcement(
    *,
    vcpus=2,
    memory_mib=4096,
    pids_max=512,
    scratch_mib=16384,
    rootfs_dir=None,
    require_network_deny=True,
):
    """Verify bwrap isolation, kernel-bounded tmpfs scratch, network denial, and live cgroup v2 limits.

    Refuses to report enforced limits unless actual kernel isolation,
    unprivileged kernel-bounded tmpfs workspace mounts, and in-scope effective
    cgroup v2 limits (memory, zero swap, pids, cpu, io) all succeed live.
    """
    for binary, label in (
        (BWRAP_BIN, "bubblewrap"),
        (SYSTEMD_RUN_BIN, "systemd-run"),
        (SYSTEMCTL_BIN, "systemctl"),
        (UNSHARE_BIN, "unshare"),
        (NSENTER_BIN, "nsenter"),
        (LDD_BIN, "ldd"),
    ):
        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
            raise ConfinementError(f"{label} ({binary}) is not installed")

    scratch_mib = max(1, int(scratch_mib))
    tmpfs_bytes = min(scratch_mib * 1024 * 1024, 64 * 1024 * 1024)

    # 1. Verify bwrap with exact measured rootfs, --unshare-all, and bounded /tmp tmpfs.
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
        "--clearenv",
        "--setenv",
        "LANG",
        "C",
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
    tmp_bounded = False
    if len(tmpfs_info) == 3 and tmpfs_info[0] == "tmpfs":
        try:
            blocks, bsize = int(tmpfs_info[1]), int(tmpfs_info[2])
            if 0 < blocks * bsize <= tmpfs_bytes + 4096:
                tmp_bounded = True
        except ValueError:
            tmp_bounded = False
    if not tmp_bounded:
        raise ConfinementError(f"bounded tmpfs /tmp probe failed: {probe.stdout.strip()}")

    # 2. Verify kernel-enforced aggregate workspace tmpfs mount inside unprivileged user+mount ns.
    with tempfile.TemporaryDirectory(prefix="gp-ws-probe-") as ws_probe_dir:
        ws_probe = subprocess.run(
            [
                UNSHARE_BIN,
                "--user",
                "--map-root-user",
                "--mount",
                "/bin/sh",
                "-c",
                'set -eu; mount -t tmpfs -o size=1048576,mode=0700 tmpfs "$1"; stat -f -c "%T %b %S" "$1"',
                "gp-probe",
                ws_probe_dir,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        ws_parts = ws_probe.stdout.strip().split()
        ws_bounded = False
        if ws_probe.returncode == 0 and len(ws_parts) == 3 and ws_parts[0] == "tmpfs":
            try:
                if 0 < int(ws_parts[1]) * int(ws_parts[2]) <= 1048576 + 4096:
                    ws_bounded = True
            except ValueError:
                ws_bounded = False
        if not ws_bounded:
            raise ConfinementError(
                f"kernel-bounded workspace tmpfs probe failed: {ws_probe.stderr.strip() or ws_probe.stdout.strip()}"
            )

    # 3. Verify systemd --user cgroup v2 scope effective limits inside the live scope.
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


_VALID_STOPPED_STATE_PAIRS = frozenset({("inactive", "dead"), ("failed", "failed")})
_VALID_ACTIVE_STATE_PAIRS = frozenset(
    {
        ("active", "active"),
        ("active", "running"),
        ("active", "abandoned"),
        ("activating", "start"),
        ("deactivating", "stop-sigterm"),
        ("deactivating", "stop-sigkill"),
        ("deactivating", "final-sigterm"),
        ("deactivating", "final-sigkill"),
    }
)


def _verify_unit_stopped(unit, *, timeout_seconds):
    """Return `(stopped_ok, residual_pids, unverified)` using strict fail-closed systemd checks."""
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
        timeout=max(0.1, float(timeout_seconds)),
        check=False,
    )
    if check.returncode != 0:
        return False, -1, True

    props = {}
    for line in check.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()

    required_keys = ("LoadState", "ActiveState", "SubState", "ControlGroup")
    if any(k not in props for k in required_keys):
        return False, -1, True

    load_state = props["LoadState"]
    active_state = props["ActiveState"]
    sub_state = props["SubState"]
    cg = props["ControlGroup"]
    state_pair = (active_state, sub_state)

    if load_state == "not-found":
        if state_pair != ("inactive", "dead") or cg != "":
            return False, -1, True
        return True, 0, False

    if load_state != "loaded":
        return False, -1, True

    residual = 0
    if state_pair in _VALID_STOPPED_STATE_PAIRS:
        pass
    elif state_pair in _VALID_ACTIVE_STATE_PAIRS:
        residual += 1
    else:
        return False, -1, True

    if cg != "":
        if not cg.startswith("/"):
            return False, -1, True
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
                return False, -1, True

    return residual == 0, residual, False


class IsolatedJobWorkspace:
    """Disposable per-job kernel-bounded tmpfs workspace shared only across steps of one job.

    A per-job mount-namespace holder mounts kernel-enforced `tmpfs` ceilings on
    `/workspace` (`size=<scratch_mib>M`) and `/gp-cmd` (`size=1M`). Each step
    enters that mount namespace inside a fresh systemd-run cgroup v2 scope +
    non-root capability-dropped `bwrap --unshare-all` sandbox with an exact
    measured rootfs, read-only `/gp-script`, symlink-safe path/command checks,
    and kernel-enforced network denial.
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
        self._holder_proc = None
        self._holder_unit = None
        self._job_slice = None
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._units_launched = []
        self._launch_seq = 0

    def _spawn_remove_tree(self, path):
        """Spawn an isolated killable subprocess to remove `path` so teardown never outlives its deadline."""
        return subprocess.Popen(
            [sys.executable, "-c", _DELETE_TREE_PY, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _safe_claim_token(self):
        return re.sub(r"[^a-zA-Z0-9]", "", str(self.claim_id))[:16] or "job"

    def _ensure_workspace_mounts(self):
        if self._holder_proc is not None and self._holder_proc.poll() is None:
            return
        vcpus = max(1, int(self.limits.get("vcpus", 2)))
        memory_mib = max(64, int(self.limits.get("memory_mib", 4096)))
        pids_max = max(16, int(self.limits.get("pids_max", 512)))
        scratch_mib = max(1, int(self.limits.get("scratch_mib", 16384)))
        scratch_bytes = scratch_mib * 1024 * 1024

        # Place both the persistent tmpfs holder and every step under one bounded per-job systemd slice.
        # Avoid extra hyphens in the leaf name so systemd does not create nested parent slices per claim.
        safe_id = self._safe_claim_token()
        job_slice = f"gpact-{safe_id}.slice"
        self._job_slice = job_slice
        prop_res = subprocess.run(
            [
                SYSTEMCTL_BIN,
                "--user",
                "set-property",
                "--runtime",
                job_slice,
                f"MemoryMax={memory_mib}M",
                "MemorySwapMax=0",
                f"TasksMax={pids_max + 16}",
                f"CPUQuota={vcpus * 100}%",
                "IOWeight=100",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if prop_res.returncode != 0:
            raise ConfinementError(
                f"Failed to enforce job slice limits on {job_slice}: {prop_res.stderr.strip()}"
            )

        ws_unit = f"gp-act-{safe_id}-ws.scope"
        self._holder_unit = ws_unit
        self._units_launched.append(ws_unit)

        holder_cmd = [
            SYSTEMD_RUN_BIN,
            "--user",
            "--scope",
            "--quiet",
            f"--slice={job_slice}",
            f"--unit={ws_unit}",
            "-p",
            f"MemoryMax={memory_mib}M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            "TasksMax=16",
            UNSHARE_BIN,
            "--user",
            "--map-root-user",
            "--mount",
            "/bin/sh",
            "-c",
            'set -eu; mount -t tmpfs -o "size=$1,mode=0700" tmpfs "$2"; '
            'mount -t tmpfs -o "size=$3,mode=0700" tmpfs "$4"; '
            "echo READY; exec sleep 86400",
            "gp-ws",
            str(scratch_bytes),
            str(self.workspace_dir),
            str(CMD_TMPFS_BYTES),
            str(self.cmd_root),
        ]
        proc = subprocess.Popen(
            holder_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], 5.0)
        line = proc.stdout.readline().strip() if ready else ""
        if line != "READY" or proc.poll() is not None:
            err = ""
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                _, err = proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            subprocess.run(
                [SYSTEMCTL_BIN, "--user", "revert", job_slice],
                capture_output=True,
                timeout=5,
                check=False,
            )
            raise ConfinementError(f"Failed to mount kernel-bounded workspace tmpfs: {err.strip()}")
        self._holder_proc = proc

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
        return f"gp-act-{self._safe_claim_token()}-s{ordinal}.scope"

    def run_shell_step(
        self,
        *,
        ordinal,
        shell,
        script,
        env,
        working_directory="",
        timeout_seconds=1800,
        argv=None,
        action_dir=None,
        gateway=None,
    ):
        """Execute one confined step and return (exit_code, signal_num, output, cmd_files, cancelled).

        `argv` replaces the shell (for example `["/usr/bin/node", "/gp-script/action/main.js"]`).
        `action_dir` is a host directory mounted read-only at `/gp-script/action`. `gateway`
        (`{"socket_dir", "port"}`) exposes the job gateway on sandbox loopback `port` through a relay;
        without it the step has no network at all.
        """
        if self._cancelled.is_set():
            return None, None, "", {}, True

        self._ensure_workspace_mounts()
        assert self._holder_proc is not None
        holder_pid = self._holder_proc.pid
        # Composite sub-steps and post hooks reuse an ordinal; every launch gets its own unit and files.
        self._launch_seq += 1
        launch_id = f"{ordinal}-{self._launch_seq}"
        step_name = f"step-{launch_id}"
        step_cmd_dir = self.cmd_root / step_name

        # Prepare step command files & validate working_directory via O_NOFOLLOW inside the workspace mount ns.
        prep = subprocess.run(
            [
                NSENTER_BIN,
                "--preserve-credentials",
                "--user",
                "--mount",
                "-t",
                str(holder_pid),
                sys.executable,
                "-c",
                _NS_PREPARE_STEP_PY,
                str(self.workspace_dir),
                str(self.cmd_root),
                step_name,
            ],
            # The directory may come from a template that reads a secret, so it stays off argv.
            input=working_directory or "",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if prep.returncode != 0:
            detail = (prep.stderr or prep.stdout).strip() or "working_directory validation failed"
            return 126, None, f"confinement error: {detail}\n", {}, False
        workdir = prep.stdout.strip() or "/workspace"

        # Mount step script in a dedicated read-only directory separate from writable /gp-cmd.
        # The script may hold secret values, so the host file stays an empty mount point and the
        # content arrives through a pipe (`--ro-bind-data`).
        step_script_dir = self.script_root / step_name
        step_script_dir.mkdir(mode=0o700, exist_ok=True)
        script_file = step_script_dir / "run.sh"
        script_file.write_text("", encoding="utf-8")
        os.chmod(script_file, 0o400)
        if action_dir is not None:
            (step_script_dir / "action").mkdir(mode=0o700, exist_ok=True)
        if gateway is not None:
            (step_script_dir / "gw").mkdir(mode=0o700, exist_ok=True)
            relay = step_script_dir / "relay.js"
            relay.write_text(_GATEWAY_RELAY_JS, encoding="utf-8")
            launch = step_script_dir / "launch.sh"
            launch.write_text(_GATEWAY_LAUNCH_SH, encoding="utf-8")
            os.chmod(relay, 0o400)
            os.chmod(launch, 0o400)

        vcpus = max(1, int(self.limits.get("vcpus", 2)))
        memory_mib = max(64, int(self.limits.get("memory_mib", 4096)))
        pids_max = max(16, int(self.limits.get("pids_max", 512)))
        scratch_mib = max(1, int(self.limits.get("scratch_mib", 16384)))
        scratch_bytes = scratch_mib * 1024 * 1024
        tmpfs_bytes = min(scratch_bytes, MAX_TMPFS_BYTES)
        fsize_blocks = max(1, scratch_bytes // 512)

        unit = self._step_unit_name(launch_id)
        self._units_launched.append(unit)

        shell_argv = ["/usr/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "/gp-script/run.sh"]
        if shell == "sh":
            shell_argv = ["/bin/sh", "-e", "/gp-script/run.sh"]
        if argv is not None:
            shell_argv = [str(a) for a in argv]
        if gateway is not None:
            shell_argv = ["/bin/sh", "/gp-script/launch.sh", *shell_argv]

        step_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "LANG": "C",
            "LC_ALL": "C",
            "TERM": "dumb",
            **env,
            "GITHUB_WORKSPACE": "/workspace",
            "GITHUB_ENV": "/gp-cmd/env",
            "GITHUB_OUTPUT": "/gp-cmd/output",
            "GITHUB_PATH": "/gp-cmd/path",
            "GITHUB_STEP_SUMMARY": "/gp-cmd/summary",
            "GITHUB_STATE": "/gp-cmd/state",
            "RUNNER_TEMP": "/tmp",
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
        }
        if gateway is not None:
            step_env["GP_GATEWAY_PORT"] = str(int(gateway["port"]))

        # Environment values and the working directory may hold secrets. systemd-run logs its
        # command line to the journal and /proc shows it, so they travel in a pipe read by
        # `bwrap --args`. Arguments there are NUL-separated, so a NUL would split them.
        private_args = ["--chdir", workdir]
        for k, v in sorted(step_env.items()):
            private_args.extend(["--setenv", k, str(v)])
        if any("\0" in arg for arg in private_args) or any("=" in k or not k for k in step_env):
            return 126, None, "confinement error: invalid environment variable\n", {}, False
        args_data = b"".join(arg.encode("utf-8", "surrogateescape") + b"\0" for arg in private_args)
        script_data = (script or "").encode("utf-8")

        args_read, args_write = os.pipe()
        script_read, script_write = os.pipe()

        host_uid = os.getuid()
        host_gid = os.getgid()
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
            "--ro-bind-data",
            str(script_read),
            "/gp-script/run.sh",
            *(["--ro-bind", str(action_dir), "/gp-script/action"] if action_dir is not None else []),
            *(["--ro-bind", str(gateway["socket_dir"]), "/gp-script/gw"] if gateway is not None else []),
            "--unshare-all",
            "--uid",
            str(host_uid),
            "--gid",
            str(host_gid),
            "--cap-drop",
            "ALL",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--args",
            str(args_read),
        ]
        bwrap_cmd.extend(shell_argv)

        verify_snippet = _in_scope_verify_shell_snippet(
            memory_mib * 1024 * 1024, pids_max, fsize_blocks
        )
        cmd = [
            SYSTEMD_RUN_BIN,
            "--user",
            "--scope",
            "--quiet",
            f"--slice={self._job_slice}",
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
            NSENTER_BIN,
            "--preserve-credentials",
            "--user",
            "--mount",
            "-t",
            str(holder_pid),
            *bwrap_cmd,
        ]

        try:
            # systemd-run --scope, sh, nsenter and bwrap all exec in place, so the read ends
            # reach bwrap under the same numbers.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(args_read, script_read),
            )
        except BaseException:
            os.close(args_write)
            os.close(script_write)
            raise
        finally:
            os.close(args_read)
            os.close(script_read)
        # A pipe holds 64 KiB, so each blob is written from its own thread. A write ends when bwrap
        # has read it, or with EPIPE once the launch exits and closes the read ends.
        for fd, data in ((args_write, args_data), (script_write, script_data)):
            threading.Thread(target=_write_and_close, args=(fd, data), daemon=True).start()
        with self._lock:
            self._active_proc = proc
            self._active_unit = unit

        buf = bytearray()
        truncated = False
        timed_out = False
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))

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
            "GITHUB_ENV": "",
            "GITHUB_OUTPUT": "",
            "GITHUB_PATH": "",
            "GITHUB_STEP_SUMMARY": "",
            "GITHUB_STATE": "",
        }
        output_overflow = False
        if self._holder_proc.poll() is None:
            read_res = subprocess.run(
                [
                    NSENTER_BIN,
                    "--preserve-credentials",
                    "--user",
                    "--mount",
                    "-t",
                    str(holder_pid),
                    sys.executable,
                    "-c",
                    _NS_READ_CMD_FILES_PY,
                    str(step_cmd_dir),
                    str(MAX_CMD_FILE_BYTES),
                    str(MAX_OUTPUT_FILE_BYTES),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if read_res.returncode == 0 and read_res.stdout.strip():
                try:
                    loaded = json.loads(read_res.stdout)
                    if isinstance(loaded, dict):
                        for k in parsed_files:
                            if isinstance(loaded.get(k), str):
                                parsed_files[k] = loaded[k]
                        output_overflow = loaded.get("_overflow") == ["GITHUB_OUTPUT"]
                except json.JSONDecodeError:
                    pass
        if output_overflow:
            parsed_files["GITHUB_OUTPUT"] = ""
            out_text += OUTPUT_FILE_OVERFLOW_DIAGNOSTIC
            # An earlier failure, a timeout or a cancellation keeps its own result.
            if exit_code == 0 and signal_num is None and not self._cancelled.is_set():
                exit_code = 1

        return exit_code, signal_num, out_text, parsed_files, self._cancelled.is_set()

    def read_workspace_file(self, path, *, max_bytes=65536):
        """Return up to `max_bytes` of a regular workspace file as text, or None when unavailable.

        Accepts `/workspace/...` or workspace-relative paths; symlinks and escapes are refused.
        """
        rel = path[len("/workspace/"):] if path.startswith("/workspace/") else path
        if rel.startswith("/") or self._holder_proc is None or self._holder_proc.poll() is not None:
            return None
        res = subprocess.run(
            [
                NSENTER_BIN,
                "--preserve-credentials",
                "--user",
                "--mount",
                "-t",
                str(self._holder_proc.pid),
                sys.executable,
                "-I",
                "-c",
                _NS_READ_FILE_PY,
                str(self.workspace_dir),
                rel,
                str(max_bytes),
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            return None
        return res.stdout.decode("utf-8", "replace")

    def export_workspace_dir(self, rel_dir, dest_dir, *, max_files=4096, max_bytes=64 * 1024 * 1024):
        """Copy workspace subdirectory `rel_dir` out of the job tmpfs into host `dest_dir`.

        Local actions run from this immutable snapshot, so the bytes that were re-hashed are the bytes
        that execute. Symlinks, special files and oversized trees are refused.
        """
        self._ensure_workspace_mounts()
        assert self._holder_proc is not None
        res = subprocess.run(
            [
                NSENTER_BIN,
                "--preserve-credentials",
                "--user",
                "--mount",
                "-t",
                str(self._holder_proc.pid),
                sys.executable,
                "-I",
                "-c",
                _NS_EXPORT_DIR_PY,
                str(self.workspace_dir),
                rel_dir,
                str(max_files),
                str(max_bytes),
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            detail = res.stderr.decode("utf-8", "replace").strip() or "export failed"
            raise ConfinementError(f"local action export failed: {detail}")
        dest = Path(dest_dir)
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = dest.resolve()
        with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:") as tf:
            for member in tf.getmembers():
                parts = [p for p in member.name.split("/") if p not in ("", ".")]
                if not parts or any(p == ".." for p in parts) or not (member.isreg() or member.isdir()):
                    raise ConfinementError("local action export contained an unsafe entry")
                target = (root / Path(*parts)).resolve()
                if not target.is_relative_to(root):
                    raise ConfinementError("local action export escaped its destination")
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fobj = tf.extractfile(member)
                target.write_bytes(fobj.read() if fobj is not None else b"")
                os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
        return dest

    def teardown(self, *, timeout_seconds=60):
        """Stop holder + step scopes, remove base_dir within `timeout_seconds`, and fail closed on any gap."""
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        residual = 0
        unverified = False
        timed_out = False

        if self._holder_proc is not None:
            if self._holder_proc.poll() is None:
                try:
                    os.killpg(self._holder_proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    try:
                        self._holder_proc.wait(timeout=min(2.0, remaining))
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(self._holder_proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            self._holder_proc.wait(timeout=min(1.0, max(0.05, deadline - time.monotonic())))
                        except subprocess.TimeoutExpired:
                            timed_out = True
                else:
                    timed_out = True
            for stream in (self._holder_proc.stdout, self._holder_proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._holder_proc = None

        units_to_check = list(self._units_launched)
        if self._job_slice is not None:
            units_to_check.append(self._job_slice)

        for unit in units_to_check:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                subprocess.run(
                    [SYSTEMCTL_BIN, "--user", "stop", unit],
                    capture_output=True,
                    text=True,
                    timeout=min(5.0, max(0.1, remaining)),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                break
            except OSError:
                unverified = True
                continue

            if unit == self._job_slice:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    revert_res = subprocess.run(
                        [SYSTEMCTL_BIN, "--user", "revert", unit],
                        capture_output=True,
                        text=True,
                        timeout=min(5.0, max(0.1, remaining)),
                        check=False,
                    )
                    if revert_res.returncode != 0:
                        unverified = True
                except subprocess.TimeoutExpired:
                    timed_out = True
                    break
                except OSError:
                    unverified = True
                    continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                stopped_ok, unit_residual, unit_unverified = _verify_unit_stopped(
                    unit, timeout_seconds=min(5.0, max(0.1, remaining))
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                break
            except OSError:
                unverified = True
                continue

            if unit_unverified:
                unverified = True
            elif not stopped_ok:
                residual += max(1, unit_residual)
            elif unit != self._job_slice:
                remaining = deadline - time.monotonic()
                if remaining > 0.1:
                    try:
                        subprocess.run(
                            [SYSTEMCTL_BIN, "--user", "reset-failed", unit],
                            capture_output=True,
                            text=True,
                            timeout=min(2.0, remaining),
                            check=False,
                        )
                    except (OSError, subprocess.SubprocessError):
                        pass

        # Remove workspace via a killable subprocess so ZERO deletion work continues after deadline.
        workspace_removed = False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
        elif self.base_dir.exists():
            rm_proc = self._spawn_remove_tree(self.base_dir)
            try:
                rm_proc.wait(timeout=max(0.01, deadline - time.monotonic()))
                if rm_proc.returncode == 0 and time.monotonic() <= deadline:
                    workspace_removed = not self.base_dir.exists()
                elif time.monotonic() > deadline:
                    timed_out = True
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(rm_proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        rm_proc.kill()
                    except OSError:
                        pass
                try:
                    rm_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                workspace_removed = False
        else:
            workspace_removed = True

        if time.monotonic() > deadline:
            timed_out = True

        return {
            "scope_id": self.scope_id,
            "workspace_removed": (not timed_out) and workspace_removed,
            "scope_stopped": (not unverified) and (not timed_out) and (residual == 0),
            "residual_processes": -1 if (unverified or timed_out) else residual,
            "units_checked": len(units_to_check),
            "cleanup_timed_out": timed_out,
        }
