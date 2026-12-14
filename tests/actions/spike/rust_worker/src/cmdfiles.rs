//! GitHub Actions file commands (`GITHUB_OUTPUT`, `GITHUB_ENV`, `GITHUB_PATH`, `GITHUB_STATE`,
//! `GITHUB_STEP_SUMMARY`) and stdout workflow commands (`::set-output`, `::save-state`, etc.).

#![forbid(unsafe_code)]

use std::fs::{self, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use uuid::Uuid;

#[derive(Debug, Clone)]
pub struct StepCommandFiles {
    pub env_file: PathBuf,
    pub path_file: PathBuf,
    pub output_file: PathBuf,
    pub state_file: PathBuf,
    pub summary_file: PathBuf,
}

impl StepCommandFiles {
    /// Create empty command files under `<temp>/_runner_file_commands` for one step launch.
    pub fn create(temp_dir: &Path) -> io::Result<Self> {
        let dir = temp_dir.join("_runner_file_commands");
        fs::create_dir_all(&dir)?;
        let id = Uuid::new_v4().to_string();
        let make = |prefix: &str| -> io::Result<PathBuf> {
            let p = dir.join(format!("{prefix}_{id}"));
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&p)?;
            Ok(p)
        };
        Ok(Self {
            env_file: make("set_env")?,
            path_file: make("add_path")?,
            output_file: make("set_output")?,
            state_file: make("save_state")?,
            summary_file: make("step_summary")?,
        })
    }
}

/// Parse a `GITHUB_OUTPUT` / `GITHUB_ENV` / `GITHUB_STATE` file into `(key, value)` pairs.
///
/// Supports both single-line `name=value` and multiline heredoc `name<<DELIMITER\n...\nDELIMITER`,
/// matching GitHub Runner's `FileCommandManager`.
pub fn parse_kv_file(content: &str) -> io::Result<Vec<(String, String)>> {
    let mut pairs = Vec::new();
    let lines: Vec<&str> = content.lines().collect();
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        i += 1;
        if line.is_empty() {
            continue;
        }
        let eq_pos = line.find('=');
        let hd_pos = line.find("<<");
        let is_heredoc = match (eq_pos, hd_pos) {
            (Some(e), Some(h)) => h < e,
            (None, Some(_)) => true,
            _ => false,
        };
        if is_heredoc {
            let idx = hd_pos.unwrap();
            let name = line[..idx].to_string();
            let delimiter = &line[idx + 2..];
            if name.is_empty() || delimiter.is_empty() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("malformed multiline file command: {line}"),
                ));
            }
            let mut val_lines = Vec::new();
            let mut closed = false;
            while i < lines.len() {
                let next = lines[i];
                i += 1;
                if next == delimiter {
                    closed = true;
                    break;
                }
                val_lines.push(next);
            }
            if !closed {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("unterminated multiline delimiter '{delimiter}' for key '{name}'"),
                ));
            }
            pairs.push((name, val_lines.join("\n")));
        } else if let Some(idx) = eq_pos {
            let name = line[..idx].to_string();
            let value = line[idx + 1..].to_string();
            if name.is_empty() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("empty key in file command: {line}"),
                ));
            }
            pairs.push((name, value));
        } else {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("invalid file command line: {line}"),
            ));
        }
    }
    Ok(pairs)
}

/// Parse a `GITHUB_PATH` file into non-empty path lines.
pub fn parse_path_file(content: &str) -> Vec<String> {
    content
        .lines()
        .map(str::trim_end_matches_cr)
        .filter(|l| !l.is_empty())
        .map(str::to_string)
        .collect()
}

trait TrimCr {
    fn trim_end_matches_cr(&self) -> &str;
}

impl TrimCr for str {
    fn trim_end_matches_cr(&self) -> &str {
        self.strip_suffix('\r').unwrap_or(self)
    }
}

#[derive(Debug, Default)]
pub struct SecretMasker {
    secrets: Vec<String>,
}

impl SecretMasker {
    pub fn add(&mut self, raw: &str) {
        for part in raw.split(['\r', '\n']) {
            if part.is_empty() {
                continue;
            }
            if !self.secrets.iter().any(|s| s == part) {
                self.secrets.push(part.to_string());
                // Match longest secrets first so overlapping substrings cannot leak a tail.
                self.secrets.sort_by(|a, b| b.len().cmp(&a.len()));
            }
        }
    }

    pub fn mask(&self, line: &str) -> String {
        if self.secrets.is_empty() || line.is_empty() {
            return line.to_string();
        }
        let mut out = line.to_string();
        for secret in &self.secrets {
            if out.contains(secret.as_str()) {
                out = out.replace(secret.as_str(), "***");
            }
        }
        out
    }
}

#[derive(Debug, Default)]
pub struct WorkflowCommandState {
    pub stop_token: Option<String>,
    pub outputs: Vec<(String, String)>,
    pub states: Vec<(String, String)>,
    pub envs: Vec<(String, String)>,
    pub paths: Vec<String>,
    pub masks: Vec<String>,
}

impl WorkflowCommandState {
    /// Process one line of step stdout for GitHub Actions `::command ...::value` syntax.
    /// Returns `true` when the line should be suppressed from logs (such as `::add-mask::`).
    pub fn process_line(&mut self, raw_line: &str) -> bool {
        let line = raw_line.trim_start();
        if !line.starts_with("::") {
            return false;
        }
        let rest = &line[2..];
        let Some(sep) = rest.find("::") else {
            return false;
        };
        let header = &rest[..sep];
        let value = unescape_data(&rest[sep + 2..]);

        if let Some(ref stop) = self.stop_token {
            if header.trim() == stop.as_str() && value.is_empty() {
                self.stop_token = None;
                return true;
            }
            return false;
        }

        let (cmd, props_str) = match header.find(' ') {
            Some(idx) => (header[..idx].trim(), header[idx + 1..].trim()),
            None => (header.trim(), ""),
        };
        let mut props = Vec::new();
        if !props_str.is_empty() {
            for part in props_str.split(',') {
                if let Some((k, v)) = part.split_once('=') {
                    props.push((k.trim().to_ascii_lowercase(), unescape_property(v.trim())));
                }
            }
        }
        let prop = |name: &str| -> Option<String> {
            props
                .iter()
                .find(|(k, _)| k == name)
                .map(|(_, v)| v.clone())
        };

        match cmd.to_ascii_lowercase().as_str() {
            "stop-commands" if !value.is_empty() => {
                self.stop_token = Some(value);
                true
            }
            "set-output" => {
                if let Some(name) = prop("name") {
                    self.outputs.push((name, value));
                }
                true
            }
            "save-state" => {
                if let Some(name) = prop("name") {
                    self.states.push((name, value));
                }
                true
            }
            "set-env" => {
                if let Some(name) = prop("name") {
                    self.envs.push((name, value));
                }
                true
            }
            "add-path" if !value.is_empty() => {
                self.paths.push(value);
                true
            }
            "add-mask" => {
                if !value.is_empty() {
                    self.masks.push(value);
                }
                true
            }
            _ => false,
        }
    }
}

fn unescape_data(s: &str) -> String {
    s.replace("%0D", "\r")
        .replace("%0d", "\r")
        .replace("%0A", "\n")
        .replace("%0a", "\n")
        .replace("%25", "%")
}

fn unescape_property(s: &str) -> String {
    s.replace("%0D", "\r")
        .replace("%0d", "\r")
        .replace("%0A", "\n")
        .replace("%0a", "\n")
        .replace("%3A", ":")
        .replace("%3a", ":")
        .replace("%2C", ",")
        .replace("%2c", ",")
        .replace("%25", "%")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_single_and_multiline_kv() {
        let raw = "sha256=abc123\nmulti<<EOF\nline1\nline2=x\nEOF\ncache-hit=true\n";
        let got = parse_kv_file(raw).unwrap();
        assert_eq!(
            got,
            vec![
                ("sha256".into(), "abc123".into()),
                ("multi".into(), "line1\nline2=x".into()),
                ("cache-hit".into(), "true".into()),
            ]
        );
    }

    #[test]
    fn processes_stdout_commands_and_stop_token() {
        let mut st = WorkflowCommandState::default();
        assert!(st.process_line("::save-state name=isPost::true"));
        assert!(st.process_line("::add-mask::super-secret-token"));
        assert!(st.process_line("::stop-commands::endtok"));
        assert!(!st.process_line("::set-output name=ignored::nope"));
        assert!(st.process_line("::endtok::"));
        assert!(st.process_line("::set-output name=val::a%0Ab%25c"));
        assert!(!st.process_line("ordinary log line"));
        assert_eq!(st.states, vec![("isPost".into(), "true".into())]);
        assert_eq!(st.masks, vec!["super-secret-token".to_string()]);
        assert_eq!(st.outputs, vec![("val".into(), "a\nb%c".into())]);
    }

    #[test]
    fn masks_registered_secrets_longest_first() {
        let mut masker = SecretMasker::default();
        masker.add("abc");
        masker.add("abcdef");
        masker.add("line1\nline2");
        assert_eq!(masker.mask("tok=abcdef x=abc y=line2"), "tok=*** x=*** y=***");
    }
}
