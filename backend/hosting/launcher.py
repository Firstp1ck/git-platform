"""Trusted scope entry point. Run with the system interpreter, isolated and without site."""

import os
import select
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


# Keep isolation diagnostics off the output pipe until inside the new namespaces.
ENTRY = """import os,sys
if not os.path.isfile(sys.argv[1]) or not os.access(sys.argv[1],os.X_OK):
    os._exit(74)
os.dup2(1,2)
os.write(1,b'J')
try:
    os.execve(sys.argv[1],sys.argv[1:],{'PATH':'/usr/bin','HOME':'/tmp','LANG':'C.UTF-8'})
except OSError:
    os._exit(74)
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


if __name__ == "__main__":
    sys.exit(launch(*sys.argv[1:]))
