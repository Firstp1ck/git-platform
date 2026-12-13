"""Trusted scope entry point. Run with the system interpreter, isolated and without site."""

import os
import select
import shutil
import signal
import stat
import sys
from pathlib import Path
from time import monotonic

LIMITS = {
    "cpu.max": "100000 100000",
    "memory.max": "268435456",
    "memory.swap.max": "0",
    "pids.max": "32",
}


def group(pid="self"):
    line = Path(f"/proc/{pid}/cgroup").read_text().strip()
    if not line.startswith("0::/") or "\n" in line or ".." in line.split("/"):
        raise ValueError("Unified cgroup required")
    return Path("/sys/fs/cgroup" + line[3:])


def verify(path, pid):
    if group(pid) != path or any(
        (path / name).read_text().strip() != value for name, value in LIMITS.items()
    ):
        raise ValueError("Scope limits")


def permitted():
    until = monotonic() + 5
    os.write(1, b"R")
    data = b""
    while (remaining := until - monotonic()) > 0 and select.select([0], [], [], remaining)[0]:
        part = os.read(0, 2)
        if not part:
            return data == b"!"
        data += part
        if data != b"!":
            return False
    return False


# Popen waits for exec's close-on-exec pipe. Buffer job output separately until
# that handshake succeeds. Length-prefixed chunks separate arbitrary job bytes
# from the signed wait result, which bubblewrap cannot relay via its exit code.
ENTRY = """import ctypes,os,select,stat,subprocess,sys
# Protect the trusted transport from same-UID jobs in this PID namespace.
prctl = ctypes.CDLL(None).prctl
PR_SET_DUMPABLE, PR_GET_DUMPABLE = 4, 3
if prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 or prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0:
    os._exit(74)
try:
    job = subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={'PATH':'/usr/bin','HOME':'/tmp','LANG':'C.UTF-8'})
except OSError:
    os._exit(74)
os.write(1,b'J')
# Descendants can retain stdout. Drain queued bytes without waiting for them.
while True:
    done = job.poll() is not None
    if not select.select([job.stdout], [], [], 0 if done else 0.04)[0]:
        if done:
            break
        continue
    chunk = os.read(job.stdout.fileno(), 65536)
    if not chunk:
        break
    sys.stdout.buffer.write(len(chunk).to_bytes(4, 'big'))
    sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
code = job.wait()
sys.stdout.buffer.write(bytes(4) + code.to_bytes(2, 'big', signed=True))
if not code and sys.argv[1]:
    body = b""
    try:
        path = "/tmp/" + sys.argv[1]
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= 8*1024**2:
                data = stream.read(info.st_size + 1)
                if len(data) == info.st_size:
                    body = data
    except OSError:
        pass
    sys.stdout.buffer.write(len(body).to_bytes(4, 'big'))
    sys.stdout.buffer.write(body)
"""


def launch(expected, workspace, *argv):
    verify(Path(expected), os.getpid())
    if not permitted():
        return 74
    os.close(0)
    if os.open("/dev/null", os.O_RDONLY) != 0:
        return 74
    os.set_inheritable(0, True)
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-net",
        "--unshare-uts",
        "--unshare-cgroup",
        "--disable-userns",
        "--assert-userns-disabled",
        "--cap-drop",
        "ALL",
        "--new-session",
        "--die-with-parent",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        if os.path.islink(name):
            destination = os.path.realpath(name)
            if not destination.startswith("/usr/"):
                return 74
            args.extend(["--symlink", destination, name])
    args.extend(
        [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--ro-bind",
            workspace,
            "/src",
            "--size",
            "8388608",
            "--tmpfs",
            "/tmp",
            "--remount-ro",
            "/",
            "--chdir",
            "/src",
            "--",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-S",
            "-c",
            ENTRY,
            *argv,
        ]
    )
    os.execve(args[0], args, {})


def identity(path):
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise ValueError("Unexpected workspace")
    return f"{info.st_dev}:{info.st_ino}"


def staging(path):
    return path.with_name(path.name + ".stage")


def remove(path, expected, deadline):
    # Bound cleanup even if the supervising worker dies while we hold its lock.
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError()
    signal.setitimer(signal.ITIMER_REAL, left)
    stage = staging(path)
    try:
        actual = identity(stage)
    except FileNotFoundError:
        pass
    else:
        if expected and actual != expected:
            raise ValueError("Unexpected staging directory")
        # The only path allowed before registration can never contain an export.
        stage.rmdir()
    try:
        actual = identity(path)
    except FileNotFoundError:
        return
    if actual != expected:
        raise ValueError("Unexpected workspace")
    shutil.rmtree(path)


if __name__ == "__main__":
    if sys.argv[1] == "--remove":
        remove(Path(sys.argv[2]), sys.argv[3], float(sys.argv[4]))
    else:
        sys.exit(launch(*sys.argv[1:]))
