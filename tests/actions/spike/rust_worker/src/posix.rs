//! Isolated POSIX helpers for inherited spawnclient pipe FDs and child signalling.

use std::fs::File;
use std::io;
use std::os::fd::{FromRawFd, RawFd};

/// Adopt an inherited file descriptor passed on the `spawnclient <in_fd> <out_fd>` CLI.
///
/// Precondition: `fd` must be an open, exclusively owned descriptor >= 3 inherited from
/// the parent supervisor (never stdin/stdout/stderr).
pub fn adopt_pipe_fd(fd: i32) -> io::Result<File> {
    if fd < 3 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("refusing to adopt stdio or negative fd: {fd}"),
        ));
    }
    // Verify the descriptor is actually open before taking ownership.
    let flags = unsafe { libc::fcntl(fd as RawFd, libc::F_GETFD) };
    if flags < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_fd(fd as RawFd) })
}

/// Send SIGINT to a child process ID. Returns Ok(()) even if the process already exited (ESRCH).
pub fn send_sigint(pid: u32) -> io::Result<()> {
    send_signal(pid, libc::SIGINT)
}

/// Send SIGTERM to a child process ID. Returns Ok(()) even if the process already exited (ESRCH).
pub fn send_sigterm(pid: u32) -> io::Result<()> {
    send_signal(pid, libc::SIGTERM)
}

fn send_signal(pid: u32, sig: i32) -> io::Result<()> {
    let raw_pid = i32::try_from(pid)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "pid overflows i32"))?;
    if raw_pid <= 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "refusing to signal pid <= 0",
        ));
    }
    let rc = unsafe { libc::kill(raw_pid, sig) };
    if rc == 0 {
        return Ok(());
    }
    let err = io::Error::last_os_error();
    if err.raw_os_error() == Some(libc::ESRCH) {
        return Ok(());
    }
    Err(err)
}
