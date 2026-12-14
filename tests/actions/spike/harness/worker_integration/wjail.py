"""Exec allowlist for the Worker domain with Landlock.

The Worker is unmodified, so nothing in it can be relied on to launch steps
only through the launch client. The guest applies this allowlist to the
Worker's process tree before Runner.Worker starts. Afterwards an execve of
anything outside the allowlist fails with EACCES in the kernel, whatever
path the Worker resolved (Which("bash") follows a workload-controlled
GITHUB_PATH, and HashFilesFunction, plugins and docker paths would exec
directly). Shared libraries mapped by the loader are not affected; only
execve and the ELF interpreter it opens are checked.

The allowlist for a start is: the runner's bin directory (the .NET host and
Runner.Worker), the launch client and its interpreter, tar and gzip for
action extraction, and the ELF loader. node, bash and every workspace or
temp path are absent, so a launch can only become a step through the
supervisor.

Landlock needs no privilege: the process sets no_new_privs and restricts
itself, and the restriction is inherited and cannot be lifted. ABI 1
(Linux 5.13) provides LANDLOCK_ACCESS_FS_EXECUTE, which is all this uses.
"""

import ctypes
import os

SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
LANDLOCK_ACCESS_FS_EXECUTE = 1 << 0
PR_SET_NO_NEW_PRIVS = 38

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class LandlockError(OSError):
    pass


def _check(result, what):
    if result < 0:
        err = ctypes.get_errno()
        raise LandlockError(err, f"{what}: {os.strerror(err)}")
    return result


def abi_version():
    """Landlock ABI version, or 0 when the kernel does not offer it."""
    result = libc.syscall(SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0),
                          ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION))
    return result if result > 0 else 0


def restrict_exec(allowed):
    """Allow execve only of files at or beneath the given paths, for this process and its descendants.

    Raises LandlockError when the kernel refuses; the caller must then not
    start the Worker, because an unrestricted Worker could launch steps
    outside the supervisor.
    """
    attr = RulesetAttr(LANDLOCK_ACCESS_FS_EXECUTE)
    ruleset = _check(libc.syscall(SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)),
                                  ctypes.c_uint32(0)), "landlock_create_ruleset")
    try:
        for path in allowed:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathBeneathAttr(LANDLOCK_ACCESS_FS_EXECUTE, fd)
                _check(libc.syscall(SYS_LANDLOCK_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                                    ctypes.byref(rule), ctypes.c_uint32(0)), f"landlock_add_rule {path}")
            finally:
                os.close(fd)
        _check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "prctl(PR_SET_NO_NEW_PRIVS)")
        _check(libc.syscall(SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0)),
               "landlock_restrict_self")
    finally:
        os.close(ruleset)


def elf_interpreter(path):
    """PT_INTERP of an ELF executable, or None (static or not ELF)."""
    with open(path, "rb") as handle:
        header = handle.read(64)
        if header[:4] != b"\x7fELF" or header[4] != 2:
            return None
        phoff = int.from_bytes(header[32:40], "little")
        phentsize = int.from_bytes(header[54:56], "little")
        phnum = int.from_bytes(header[56:58], "little")
        for i in range(phnum):
            handle.seek(phoff + i * phentsize)
            entry = handle.read(phentsize)
            if int.from_bytes(entry[0:4], "little") == 3:
                offset = int.from_bytes(entry[8:16], "little")
                size = int.from_bytes(entry[32:40], "little")
                handle.seek(offset)
                return handle.read(size).rstrip(b"\0").decode()
    return None


def worker_allowlist(runner, client, interpreter, tar="/usr/bin/tar", gzip="/usr/bin/gzip"):
    """The fixed allowlist for one start, with each binary's ELF loader added."""
    paths = [runner.rstrip("/") + "/bin", client, interpreter, tar, gzip]
    loaders = {elf_interpreter(p) for p in (runner.rstrip("/") + "/bin/Runner.Worker", interpreter, tar, gzip)
               if os.path.isfile(p)}
    return paths + sorted(l for l in loaders if l)
