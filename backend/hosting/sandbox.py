"""Launch one transient scope and prove it has drained before releasing its source."""

import os
import re
import select
import subprocess
import time
from pathlib import Path

from . import launcher

LOG_LIMIT = 256 * 1024
ROOT = Path("/sys/fs/cgroup")
PROPERTIES = (
    "LoadState,ActiveState,InvocationID,ControlGroup,Slice,OOMPolicy,RuntimeMaxUSec,TimeoutStopUSec"
)
ISOLATION_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


class Uncertain(Exception):
    """No proof that the recorded invocation is gone."""


class Stopped(Exception):
    def __init__(self, reason):
        self.reason = reason


def environment():
    return {"PATH": "/usr/bin", "LC_ALL": "C", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}


def remaining(deadline, maximum):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    return min(left, maximum)


def show(unit, deadline):
    result = subprocess.run(
        [
            "/usr/bin/systemctl",
            "--user",
            "--no-pager",
            "--no-ask-password",
            "show",
            "--property=" + PROPERTIES,
            unit,
        ],
        cwd="/",
        env=environment(),
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=remaining(deadline, 1),
        check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.decode().splitlines())


def unit_name(claim, index):
    return f"gp-{claim}-{index}.scope"


def location(run, index, deadline):
    unit = unit_name(run.claim, index)
    parent = launcher.group().parent
    if not parent.name.endswith(".slice") or show(unit, deadline).get("LoadState") != "not-found":
        raise ValueError("Scope unavailable")
    return unit, str(parent / unit)


def invocation(run, pid, seconds, deadline):
    path = Path(run.cgroup)
    actual = show(run.unit, deadline)
    runtime = seconds + 5
    duration = (
        f"{runtime}s" if runtime < 60 else "1min" + (f" {runtime - 60}s" if runtime > 60 else "")
    )
    expected = dict(
        LoadState="loaded",
        ActiveState="active",
        ControlGroup="/" + str(path.relative_to(ROOT)),
        Slice=path.parent.name,
        OOMPolicy="kill",
        RuntimeMaxUSec=duration,
        TimeoutStopUSec="2s",
    )
    if not expected.items() <= actual.items() or not re.fullmatch(
        "[0-9a-f]{32}", actual.get("InvocationID", "")
    ):
        raise ValueError("Scope mismatch")
    launcher.verify(path, pid)
    if (path / "cgroup.procs").read_text().split() != [str(pid)]:
        raise ValueError("Unexpected tasks")
    return actual["InvocationID"]


def drained(run, deadline):
    path = Path(run.cgroup)
    if (
        not re.fullmatch("[a-f0-9]{32}", run.claim)
        or run.unit != unit_name(run.claim, run.step_index)
        or path.name != run.unit
        or not path.is_relative_to(ROOT)
        or ".." in path.parts
        or not path.parent.name.endswith(".slice")
        or run.launch not in ("pending", "authorized")
        or (run.launch == "authorized") != bool(run.invocation)
    ):
        raise Uncertain()
    # A pending helper has no permit writer after execution-lock takeover.
    # It may register late, but can only see EOF. Never stop it by name.
    while True:
        state = show(run.unit, deadline)
        if (
            state.get("LoadState") == "not-found"
            and state.get("ActiveState") == "inactive"
            and state.get("ControlGroup") == ""
            and state.get("InvocationID") == ""
        ):
            try:
                path.stat()
            except FileNotFoundError:
                return
        elif run.invocation:
            if state.get("InvocationID") != run.invocation or state.get(
                "ControlGroup"
            ) != "/" + str(path.relative_to(ROOT)):
                raise Uncertain()
            try:
                if "populated 1" in (path / "cgroup.events").read_text().splitlines():
                    # Pin the cgroup before checking InvocationID again. A unit name
                    # can be reused between a systemctl show and a stop request.
                    with (path / "cgroup.kill").open("wb", buffering=0) as kill:
                        if show(run.unit, deadline).get("InvocationID") != run.invocation:
                            raise Uncertain()
                        kill.write(b"1")
            except FileNotFoundError:
                pass
        time.sleep(remaining(deadline, 0.04))


def cleanup(run, deadline):
    if run.unit is None:
        if any((run.launch, run.invocation, run.cgroup, run.step_index is not None)):
            raise Uncertain()
        return
    try:
        drained(run, min(deadline, time.monotonic() + 6))
    except ISOLATION_ERRORS:
        raise Uncertain() from None


def start(run, workspace, step):
    properties = [
        "CPUQuota=100%",
        "MemoryMax=256M",
        "MemorySwapMax=0",
        "TasksMax=32",
        "OOMPolicy=kill",
        f"RuntimeMaxSec={step['seconds'] + 5}s",
        "TimeoutStopSec=2s",
    ]
    command = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--no-ask-password",
        "--slice-inherit",
        "--expand-environment=no",
        "--unit=" + run.unit,
        *["--property=" + value for value in properties],
        "/usr/bin/python3",
        "-I",
        "-B",
        "-S",
        launcher.__file__,
        run.cgroup,
        str(workspace),
        step.get("artifact", {}).get("filename", ""),
        *step["argv"],
    ]
    return subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        env=environment(),
        start_new_session=True,
        bufsize=0,
    )


def read(process, size, deadline, check):
    while True:
        check()
        left = deadline - time.monotonic()
        if left <= 0:
            raise Stopped("timeout")
        if select.select([process.stdout], [], [], min(left, 0.25))[0]:
            return os.read(process.stdout.fileno(), size)


def execute(run, workspace, step, deadline, authorize, check, output, capacity):
    def exact(size):
        data = bytearray()
        while len(data) < size:
            part = read(process, size - len(data), until, check)
            if not part:
                raise Stopped("isolation")
            data.extend(part)
        return data

    process = None
    try:
        process = start(run, workspace, step)
        ready = min(deadline - 5, time.monotonic() + 5)
        if read(process, 1, ready, check) != b"R":
            raise Stopped("isolation")
        identity = invocation(run, process.pid, step["seconds"], ready)
        authorize(identity)
        remaining(ready, 1)
        process.stdin.write(b"!")
        process.stdin.close()
        until = min(deadline - 5, time.monotonic() + step["seconds"])
        if read(process, 1, until, check) != b"J":
            raise Stopped("isolation")
        while size := int.from_bytes(exact(4), "big"):
            if size > 65536:
                raise Stopped("isolation")
            left = capacity - len(output)
            output.extend(exact(min(size, left)))
            if size > left:
                raise Stopped("output_limit")
        code = int.from_bytes(exact(2), "big", signed=True)
        body = None
        if not code and "artifact" in step:
            size = int.from_bytes(exact(4), "big")
            if not 0 < size <= 8 * 1024**2:
                raise Stopped("artifact_invalid")
            body = exact(size)
        while process.poll() is None:
            check()
            time.sleep(remaining(until, 0.04))
        if process.returncode or not -64 <= code <= 255:
            raise Stopped("isolation")
        return code, body
    except (TimeoutError, subprocess.TimeoutExpired):
        raise Stopped("timeout") from None
    except ISOLATION_ERRORS:
        raise Stopped("isolation") from None
    finally:
        if process:
            process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            try:
                process.wait(timeout=remaining(deadline, 1))
            except ISOLATION_ERRORS:
                raise Uncertain() from None
