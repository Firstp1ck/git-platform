//! `Runner.Worker` drop-in replacement in Rust (`gp-worker`).
//!
//! Invoked by the confined supervisor as:
//!   `/gpw/runner/bin/Runner.Worker spawnclient <in_fd> <out_fd>`

mod action;
mod channel;
mod cmdfiles;
mod expr;
mod http;
mod posix;
mod runner;

use crate::channel::{MESSAGE_CANCEL, MESSAGE_JOB};
use crate::runner::{CancelState, JobRequest, RunnerSettings, EXIT_FAILED};
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process;
use std::thread;

fn main() {
    let code = run();
    process::exit(code);
}

fn run() -> i32 {
    let args: Vec<String> = env::args().collect();
    if args.len() != 4 || args[1] != "spawnclient" {
        eprintln!(
            "usage: {} spawnclient <in_fd> <out_fd>",
            args.first().map(String::as_str).unwrap_or("Runner.Worker")
        );
        return 2;
    }

    let in_fd: i32 = match args[2].parse() {
        Ok(fd) => fd,
        Err(_) => {
            eprintln!("gp-worker: invalid in_fd: {}", args[2]);
            return 2;
        }
    };
    let out_fd: i32 = match args[3].parse() {
        Ok(fd) => fd,
        Err(_) => {
            eprintln!("gp-worker: invalid out_fd: {}", args[3]);
            return 2;
        }
    };

    let runner_root = match resolve_runner_root() {
        Ok(p) => p,
        Err(err) => {
            eprintln!("gp-worker: {err}");
            return EXIT_FAILED;
        }
    };

    let settings_path = runner_root.join(".runner");
    let settings_raw = match fs::read_to_string(&settings_path) {
        Ok(s) => s,
        Err(err) => {
            eprintln!("gp-worker: failed to read {}: {err}", settings_path.display());
            return EXIT_FAILED;
        }
    };
    let settings: RunnerSettings = match serde_json::from_str(&settings_raw) {
        Ok(s) => s,
        Err(err) => {
            eprintln!("gp-worker: invalid .runner JSON: {err}");
            return EXIT_FAILED;
        }
    };

    let mut in_pipe = match posix::adopt_pipe_fd(in_fd) {
        Ok(f) => f,
        Err(err) => {
            eprintln!("gp-worker: cannot adopt in_fd {in_fd}: {err}");
            return EXIT_FAILED;
        }
    };
    // Adopt out_fd so it closes cleanly when the worker finishes (matches Runner.Worker).
    let _out_pipe = match posix::adopt_pipe_fd(out_fd) {
        Ok(f) => f,
        Err(err) => {
            eprintln!("gp-worker: cannot adopt out_fd {out_fd}: {err}");
            return EXIT_FAILED;
        }
    };

    let first_frame = match channel::read_frame(&mut in_pipe) {
        Ok(Some(f)) => f,
        Ok(None) => {
            eprintln!("gp-worker: unexpected EOF before job message");
            return EXIT_FAILED;
        }
        Err(err) => {
            eprintln!("gp-worker: failed reading job frame: {err}");
            return EXIT_FAILED;
        }
    };

    if first_frame.message_type != MESSAGE_JOB {
        eprintln!(
            "gp-worker: expected MESSAGE_JOB ({MESSAGE_JOB}), got {}",
            first_frame.message_type
        );
        return EXIT_FAILED;
    }

    let job: JobRequest = match serde_json::from_str(&first_frame.body) {
        Ok(j) => j,
        Err(err) => {
            eprintln!("gp-worker: invalid RunnerJobRequest JSON: {err}");
            return EXIT_FAILED;
        }
    };

    let cancel = CancelState::new();
    let cancel_reader = cancel.clone();
    thread::spawn(move || {
        while let Ok(Some(frame)) = channel::read_frame(&mut in_pipe) {
            if frame.message_type == MESSAGE_CANCEL {
                cancel_reader.request_cancel();
                break;
            }
        }
    });

    runner::run_job(&runner_root, &settings, &job, cancel)
}

fn resolve_runner_root() -> Result<PathBuf, String> {
    if let Ok(explicit) = env::var("GP_RUNNER_ROOT") {
        return Ok(PathBuf::from(explicit));
    }
    let exe = env::current_exe().map_err(|e| format!("current_exe failed: {e}"))?;
    let bin_dir = exe
        .parent()
        .ok_or_else(|| "executable has no parent directory".to_string())?;
    let root = bin_dir
        .parent()
        .ok_or_else(|| "bin directory has no parent directory".to_string())?;
    Ok(root.to_path_buf())
}
