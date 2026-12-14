//! Core GitHub Actions job runner: resolves actions, evaluates expressions, executes shell,
//! Node, and composite steps through the confined launch shims, handles cancellation, and
//! reports job completion to the Worker gateway.

#![forbid(unsafe_code)]

use crate::action::{self, ActionMetadata, ActionRuns};
use crate::cmdfiles::{self, SecretMasker, StepCommandFiles, WorkflowCommandState};
use crate::expr::{self, EvalContext, JobStatus, Value};
use crate::http;
use crate::posix;
use serde::Deserialize;
use serde_json::{json, Value as JsonValue};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use uuid::Uuid;

pub const EXIT_SUCCEEDED: i32 = 100;
pub const EXIT_FAILED: i32 = 102;
pub const EXIT_CANCELED: i32 = 103;

const CANCEL_GRACE: Duration = Duration::from_secs(10);

#[derive(Debug, Default)]
pub struct CancelState {
    job_cancelled: AtomicBool,
    step_cancelled: AtomicBool,
    active_child_pid: AtomicU32,
}

impl CancelState {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    pub fn is_cancelled(&self) -> bool {
        self.job_cancelled.load(Ordering::SeqCst)
    }

    pub fn is_step_cancelled(&self) -> bool {
        self.step_cancelled.load(Ordering::SeqCst)
    }

    pub fn request_cancel(&self) {
        self.job_cancelled.store(true, Ordering::SeqCst);
        self.step_cancelled.store(true, Ordering::SeqCst);
        let pid = self.active_child_pid.load(Ordering::SeqCst);
        if pid > 0 {
            let _ = posix::send_sigint(pid);
        }
    }

    fn begin_step(&self) {
        self.step_cancelled.store(false, Ordering::SeqCst);
    }

    fn set_active_child(&self, pid: u32) {
        self.active_child_pid.store(pid, Ordering::SeqCst);
        // Close the race window if cancel arrived right as this step's child spawned.
        if self.is_step_cancelled() && pid > 0 {
            let _ = posix::send_sigint(pid);
        }
    }

    fn clear_active_child(&self) {
        self.active_child_pid.store(0, Ordering::SeqCst);
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RunnerSettings {
    #[serde(default)]
    pub agent_name: String,
    #[serde(default)]
    pub server_url: String,
    #[serde(default = "default_work_folder")]
    pub work_folder: String,
}

fn default_work_folder() -> String {
    "_work".to_string()
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobRequest {
    pub plan: PlanRef,
    pub job_id: String,
    #[serde(default)]
    pub resources: Resources,
    #[serde(default)]
    pub context_data: BTreeMap<String, JsonValue>,
    #[serde(default)]
    pub variables: BTreeMap<String, VariableValue>,
    #[serde(default)]
    pub steps: Vec<JobStep>,
    #[serde(default)]
    pub environment_variables: Vec<JsonValue>,
    #[serde(default)]
    pub job_outputs: Option<JsonValue>,
    #[serde(default)]
    pub mask: Vec<JsonValue>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanRef {
    pub plan_id: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Resources {
    #[serde(default)]
    pub endpoints: Vec<ServiceEndpoint>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ServiceEndpoint {
    pub name: String,
    pub url: String,
    #[serde(default)]
    pub authorization: EndpointAuth,
    #[serde(default)]
    pub data: BTreeMap<String, String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EndpointAuth {
    #[serde(default)]
    pub parameters: BTreeMap<String, String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VariableValue {
    #[serde(default)]
    pub value: String,
    #[serde(default)]
    pub is_secret: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JobStep {
    #[serde(default)]
    pub context_name: String,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default)]
    pub condition: Option<String>,
    #[serde(default)]
    pub continue_on_error: Option<JsonValue>,
    #[serde(default)]
    pub environment: Option<JsonValue>,
    pub reference: StepReference,
    #[serde(default)]
    pub inputs: Option<JsonValue>,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StepReference {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(default)]
    pub repository_type: Option<String>,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(rename = "ref", default)]
    pub git_ref: Option<String>,
    #[serde(default)]
    pub path: Option<String>,
}

#[derive(Debug, Clone)]
struct PostHook {
    step_context_name: String,
    action_dir: PathBuf,
    entry: String,
    post_if: String,
    action_repository: String,
    action_ref: String,
    inputs: BTreeMap<String, String>,
    step_env: BTreeMap<String, String>,
    state: BTreeMap<String, String>,
}

#[derive(Debug, Clone)]
struct StepResultRecord {
    outcome: String,
    conclusion: String,
    outputs: BTreeMap<String, String>,
}

impl StepResultRecord {
    fn to_value(&self) -> Value {
        let outputs_val = Value::object_from_pairs(
            self.outputs
                .iter()
                .map(|(k, v)| (k.clone(), Value::String(v.clone()))),
        );
        Value::object_from_pairs([
            ("outcome".into(), Value::String(self.outcome.clone())),
            ("conclusion".into(), Value::String(self.conclusion.clone())),
            ("outputs".into(), outputs_val),
        ])
    }
}

struct RuntimeEnvInfo {
    worker_origin: String,
    run_service_url: String,
    runtime_url: String,
    runtime_token: String,
    cache_url: Option<String>,
    results_url: Option<String>,
    cache_service_v2: bool,
}

struct JobExecutor {
    temp_dir: PathBuf,
    actions_dir: PathBuf,
    workspace_dir: PathBuf,
    node_bin: PathBuf,
    bash_bin: PathBuf,
    runtime: RuntimeEnvInfo,
    cancel: Arc<CancelState>,
    job_status: JobStatus,
    github_ctx: BTreeMap<String, Value>,
    runner_ctx: BTreeMap<String, Value>,
    inputs_ctx: Value,
    needs_ctx: Value,
    matrix_ctx: Value,
    strategy_ctx: Value,
    job_env: BTreeMap<String, String>,
    prepend_paths: Vec<String>,
    step_results: BTreeMap<String, StepResultRecord>,
    post_stack: Vec<PostHook>,
    masker: Arc<Mutex<SecretMasker>>,
}

/// Run a complete job request and report completion to the gateway.
/// Returns the GitHub Runner.Worker exit code (100, 102, or 103).
pub fn run_job(
    runner_root: &Path,
    settings: &RunnerSettings,
    job: &JobRequest,
    cancel: Arc<CancelState>,
) -> i32 {
    let mut exec = match JobExecutor::new(runner_root, settings, job, cancel) {
        Ok(e) => e,
        Err(err) => {
            eprintln!("gp-worker: initialization error: {err}");
            return EXIT_FAILED;
        }
    };

    if let Err(err) = exec.prepare_remote_actions(job) {
        eprintln!("gp-worker: action preparation failed: {err}");
        exec.job_status = JobStatus::Failed;
    } else {
        for step in &job.steps {
            if !step.enabled {
                continue;
            }
            if let Err(err) = exec.execute_job_step(step) {
                eprintln!("gp-worker: step '{}' error: {err}", step.context_name);
                if exec.job_status == JobStatus::Running {
                    exec.job_status = JobStatus::Failed;
                }
            }
        }
    }

    // Run registered post hooks in reverse (LIFO) order.
    let hooks: Vec<PostHook> = exec.post_stack.drain(..).rev().collect();
    for hook in hooks {
        if let Err(err) = exec.execute_post_hook(&hook) {
            eprintln!(
                "gp-worker: post step '{}' error: {err}",
                hook.step_context_name
            );
            if exec.job_status == JobStatus::Running {
                exec.job_status = JobStatus::Failed;
            }
        }
    }

    if exec.cancel.is_cancelled() {
        exec.job_status = JobStatus::Cancelled;
    }

    let (conclusion, exit_code) = match exec.job_status {
        JobStatus::Running => ("succeeded", EXIT_SUCCEEDED),
        JobStatus::Failed => ("failed", EXIT_FAILED),
        JobStatus::Cancelled => ("canceled", EXIT_CANCELED),
    };

    let outputs = exec.evaluate_job_outputs(job);
    if let Err(err) = exec.send_complete_job(job, conclusion, outputs) {
        eprintln!("gp-worker: completejob failed: {err}");
        return EXIT_FAILED;
    }
    exit_code
}

impl JobExecutor {
    fn new(
        runner_root: &Path,
        settings: &RunnerSettings,
        job: &JobRequest,
        cancel: Arc<CancelState>,
    ) -> Result<Self, String> {
        let work_dir = runner_root.join(&settings.work_folder);
        let temp_dir = work_dir.join("_temp");
        let actions_dir = work_dir.join("_actions");
        let tool_cache_dir = work_dir.join("_tool");

        fs::create_dir_all(&temp_dir).map_err(|e| format!("create _temp: {e}"))?;
        fs::create_dir_all(&actions_dir).map_err(|e| format!("create _actions: {e}"))?;
        fs::create_dir_all(temp_dir.join("_github_workflow"))
            .map_err(|e| format!("create _github_workflow: {e}"))?;
        fs::create_dir_all(temp_dir.join("_runner_file_commands"))
            .map_err(|e| format!("create _runner_file_commands: {e}"))?;

        let endpoint = job
            .resources
            .endpoints
            .iter()
            .find(|e| e.name.eq_ignore_ascii_case("SystemVssConnection"))
            .ok_or_else(|| "missing SystemVssConnection endpoint".to_string())?;

        let runtime_token = endpoint
            .authorization
            .parameters
            .get("AccessToken")
            .cloned()
            .unwrap_or_default();

        let worker_origin = if !settings.server_url.is_empty() {
            settings.server_url.trim_end_matches('/').to_string()
        } else {
            origin_of(&endpoint.url)?
        };
        let run_service_url = format!("{}/run/", worker_origin.trim_end_matches('/'));
        let cache_url = endpoint
            .data
            .get("CacheServerUrl")
            .filter(|s| !s.is_empty())
            .cloned();
        let results_url = endpoint
            .data
            .get("ResultsServiceUrl")
            .filter(|s| !s.is_empty())
            .cloned();
        let cache_service_v2 = job
            .variables
            .get("actions_uses_cache_service_v2")
            .map(|v| v.value.eq_ignore_ascii_case("true"))
            .unwrap_or(false);

        let runtime = RuntimeEnvInfo {
            worker_origin,
            run_service_url,
            runtime_url: endpoint.url.clone(),
            runtime_token,
            cache_url,
            results_url,
            cache_service_v2,
        };

        // Decode github context and compute workspace path matching Runner.Worker layout.
        let mut github_ctx = BTreeMap::new();
        if let Some(raw_gh) = job.context_data.get("github") {
            if let Value::Object(pairs) = Value::from_context_data(raw_gh) {
                for (k, v) in pairs {
                    github_ctx.insert(k, v);
                }
            }
        }
        if let Some(tok) = job.variables.get("system.github.token") {
            github_ctx.insert("token".into(), Value::String(tok.value.clone()));
        }

        let repo_full = github_ctx
            .get("repository")
            .map(Value::to_coerced_string)
            .unwrap_or_else(|| "repo/repo".to_string());
        let repo_name = repo_full.rsplit('/').next().unwrap_or("repo");
        let workspace_dir = work_dir.join(repo_name).join(repo_name);
        if !workspace_dir.exists() {
            fs::create_dir_all(&workspace_dir).map_err(|e| format!("create workspace: {e}"))?;
        }
        github_ctx.insert(
            "workspace".into(),
            Value::String(workspace_dir.to_string_lossy().to_string()),
        );

        let event_path = temp_dir.join("_github_workflow").join("event.json");
        let event_json = github_ctx
            .get("event")
            .map(Value::to_json)
            .unwrap_or_else(|| json!({}));
        fs::write(
            &event_path,
            serde_json::to_vec_pretty(&event_json).unwrap_or_else(|_| b"{}".to_vec()),
        )
        .map_err(|e| format!("write event.json: {e}"))?;
        github_ctx.insert(
            "event_path".into(),
            Value::String(event_path.to_string_lossy().to_string()),
        );

        let mut runner_ctx = BTreeMap::new();
        runner_ctx.insert("os".into(), Value::String("Linux".into()));
        runner_ctx.insert("arch".into(), Value::String("X64".into()));
        runner_ctx.insert(
            "name".into(),
            Value::String(if settings.agent_name.is_empty() {
                "gp-worker".into()
            } else {
                settings.agent_name.clone()
            }),
        );
        runner_ctx.insert(
            "temp".into(),
            Value::String(temp_dir.to_string_lossy().to_string()),
        );
        runner_ctx.insert(
            "tool_cache".into(),
            Value::String(tool_cache_dir.to_string_lossy().to_string()),
        );
        runner_ctx.insert(
            "workspace".into(),
            Value::String(work_dir.join(repo_name).to_string_lossy().to_string()),
        );

        let inputs_ctx = job
            .context_data
            .get("inputs")
            .map(Value::from_context_data)
            .unwrap_or(Value::Null);
        let needs_ctx = job
            .context_data
            .get("needs")
            .map(Value::from_context_data)
            .unwrap_or_else(|| Value::Object(Vec::new()));
        let matrix_ctx = job
            .context_data
            .get("matrix")
            .map(Value::from_context_data)
            .unwrap_or(Value::Null);
        let strategy_ctx = job
            .context_data
            .get("strategy")
            .map(Value::from_context_data)
            .unwrap_or_else(|| Value::Object(Vec::new()));

        let bash_bin = find_in_path("bash")
            .ok_or_else(|| "could not locate bash in PATH".to_string())?;
        let node_bin = runner_root
            .join("externals")
            .join("node24")
            .join("bin")
            .join("node");

        let mut initial_masker = SecretMasker::default();
        if !runtime.runtime_token.is_empty() {
            initial_masker.add(&runtime.runtime_token);
        }
        for var in job.variables.values() {
            if var.is_secret && !var.value.is_empty() {
                initial_masker.add(&var.value);
            }
        }
        for hint in &job.mask {
            if let Some(s) = hint.as_str() {
                initial_masker.add(s);
            } else if let Some(s) = hint.get("value").and_then(JsonValue::as_str) {
                initial_masker.add(s);
            }
        }
        let masker = Arc::new(Mutex::new(initial_masker));

        let mut exec = Self {
            temp_dir,
            actions_dir,
            workspace_dir,
            node_bin,
            bash_bin,
            runtime,
            cancel,
            job_status: JobStatus::Running,
            github_ctx,
            runner_ctx,
            inputs_ctx,
            needs_ctx,
            matrix_ctx,
            strategy_ctx,
            job_env: BTreeMap::new(),
            prepend_paths: Vec::new(),
            step_results: BTreeMap::new(),
            post_stack: Vec::new(),
            masker,
        };

        // Evaluate workflow-level and job-level environment variables in order.
        for env_tok in &job.environment_variables {
            let ctx = exec.build_eval_context(None, None);
            let evaluated = expr::eval_template_token(env_tok, &ctx)?;
            if let Value::Object(pairs) = evaluated {
                for (k, v) in pairs {
                    exec.job_env.insert(k, v.to_coerced_string());
                }
            }
        }

        Ok(exec)
    }

    fn build_eval_context(
        &self,
        override_inputs: Option<&BTreeMap<String, String>>,
        override_steps: Option<&BTreeMap<String, StepResultRecord>>,
    ) -> EvalContext {
        let mut ctx = EvalContext::new(self.job_status);
        ctx.set(
            "github",
            Value::object_from_pairs(
                self.github_ctx
                    .iter()
                    .map(|(k, v)| (k.clone(), v.clone())),
            ),
        );
        ctx.set(
            "runner",
            Value::object_from_pairs(
                self.runner_ctx
                    .iter()
                    .map(|(k, v)| (k.clone(), v.clone())),
            ),
        );
        ctx.set(
            "env",
            Value::object_from_pairs(
                self.job_env
                    .iter()
                    .map(|(k, v)| (k.clone(), Value::String(v.clone()))),
            ),
        );
        ctx.set(
            "inputs",
            match override_inputs {
                Some(m) => Value::object_from_pairs(
                    m.iter().map(|(k, v)| (k.clone(), Value::String(v.clone()))),
                ),
                None => self.inputs_ctx.clone(),
            },
        );
        ctx.set("needs", self.needs_ctx.clone());
        ctx.set("matrix", self.matrix_ctx.clone());
        ctx.set("strategy", self.strategy_ctx.clone());
        let job_status_str = match self.job_status {
            JobStatus::Running => "success",
            JobStatus::Failed => "failure",
            JobStatus::Cancelled => "cancelled",
        };
        ctx.set(
            "job",
            Value::object_from_pairs([("status".into(), Value::String(job_status_str.into()))]),
        );
        let steps_map = override_steps.unwrap_or(&self.step_results);
        ctx.set(
            "steps",
            Value::object_from_pairs(
                steps_map
                    .iter()
                    .map(|(k, rec)| (k.clone(), rec.to_value())),
            ),
        );
        ctx
    }

    fn prepare_remote_actions(&self, job: &JobRequest) -> Result<(), String> {
        let mut wanted: BTreeSet<(String, String)> = BTreeSet::new();
        for step in &job.steps {
            if !step.enabled {
                continue;
            }
            if step.reference.kind.eq_ignore_ascii_case("repository")
                && step
                    .reference
                    .repository_type
                    .as_deref()
                    .unwrap_or("")
                    .eq_ignore_ascii_case("GitHub")
            {
                let name = step
                    .reference
                    .name
                    .as_ref()
                    .ok_or_else(|| "remote action missing name".to_string())?;
                let git_ref = step
                    .reference
                    .git_ref
                    .as_ref()
                    .ok_or_else(|| format!("remote action {name} missing ref"))?;
                wanted.insert((name.clone(), git_ref.clone()));
            }
        }
        if wanted.is_empty() {
            return Ok(());
        }

        let url = format!(
            "{}/actions/build/{}/jobs/{}/runnerresolve/actions",
            self.runtime.worker_origin, job.plan.plan_id, job.job_id
        );
        let actions_req: Vec<JsonValue> = wanted
            .iter()
            .map(|(action, version)| json!({ "action": action, "version": version }))
            .collect();
        let req_body = serde_json::to_vec(&json!({ "actions": actions_req }))
            .map_err(|e| format!("serialize resolve body: {e}"))?;
        let resp = http::post_json(&url, Some(&self.runtime.runtime_token), &req_body)
            .map_err(|e| format!("runnerresolve request failed: {e}"))?;
        if resp.status != 200 {
            return Err(format!("runnerresolve returned HTTP {}", resp.status));
        }
        let parsed: JsonValue = serde_json::from_slice(&resp.body)
            .map_err(|e| format!("invalid runnerresolve JSON: {e}"))?;
        let resolved_map = parsed
            .get("actions")
            .and_then(JsonValue::as_object)
            .ok_or_else(|| "runnerresolve response missing actions object".to_string())?;

        for (action_name, git_ref) in wanted {
            let key = format!("{action_name}@{git_ref}");
            let info = resolved_map
                .get(&key)
                .ok_or_else(|| format!("unresolved action: {key}"))?;
            let tar_url = info
                .get("tar_url")
                .and_then(JsonValue::as_str)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| format!("action {key} missing tar_url"))?;
            let dl = http::get_bytes(tar_url, Some(&self.runtime.runtime_token))
                .map_err(|e| format!("download {key} tarball failed: {e}"))?;
            if dl.status != 200 {
                return Err(format!("tarball {key} returned HTTP {}", dl.status));
            }
            let dest = self.remote_action_root(&action_name, &git_ref)?;
            action::extract_tar_gz(&dl.body, &dest)
                .map_err(|e| format!("extract {key}: {e}"))?;
        }
        Ok(())
    }

    fn remote_action_root(&self, owner_repo: &str, git_ref: &str) -> Result<PathBuf, String> {
        let mut parts = owner_repo.split('/');
        let owner = parts.next().filter(|s| is_safe_segment(s));
        let repo = parts.next().filter(|s| is_safe_segment(s));
        if owner.is_none() || repo.is_none() || parts.next().is_some() || !is_safe_segment(git_ref) {
            return Err(format!("invalid action reference: {owner_repo}@{git_ref}"));
        }
        Ok(self
            .actions_dir
            .join(owner.unwrap())
            .join(repo.unwrap())
            .join(git_ref))
    }

    fn execute_job_step(&mut self, step: &JobStep) -> Result<(), String> {
        let ctx = self.build_eval_context(None, None);
        let cond = step.condition.as_deref().unwrap_or("success()");
        let should_run = expr::eval_condition(cond, &ctx)?;
        if !should_run {
            self.step_results.insert(
                step.context_name.clone(),
                StepResultRecord {
                    outcome: "skipped".into(),
                    conclusion: "skipped".into(),
                    outputs: BTreeMap::new(),
                },
            );
            return Ok(());
        }

        let continue_on_error = match &step.continue_on_error {
            Some(tok) => expr::eval_template_token(tok, &ctx)?.is_truthy(),
            None => false,
        };

        let mut step_env = BTreeMap::new();
        if let Some(env_tok) = &step.environment {
            if let Value::Object(pairs) = expr::eval_template_token(env_tok, &ctx)? {
                for (k, v) in pairs {
                    step_env.insert(k, v.to_coerced_string());
                }
            }
        }

        let mut raw_inputs = BTreeMap::new();
        if let Some(inp_tok) = &step.inputs {
            if let Value::Object(pairs) = expr::eval_template_token(inp_tok, &ctx)? {
                for (k, v) in pairs {
                    raw_inputs.insert(k, v.to_coerced_string());
                }
            }
        }

        let mut step_outputs = BTreeMap::new();
        let exit_code = match step.reference.kind.to_ascii_lowercase().as_str() {
            "script" => {
                let script = raw_inputs.get("script").cloned().unwrap_or_default();
                let shell = raw_inputs.get("shell").map(String::as_str);
                let workdir = raw_inputs.get("workingDirectory").map(String::as_str);
                self.run_script_step(
                    &step.context_name,
                    &script,
                    shell,
                    workdir,
                    &step_env,
                    &mut step_outputs,
                )?
            }
            "repository" => {
                let (action_dir, action_repo, action_ref) =
                    self.resolve_step_action_dir(&step.reference)?;
                let meta = action::load_action_metadata(&action_dir)
                    .map_err(|e| format!("load action metadata: {e}"))?;
                self.run_action(
                    &step.context_name,
                    &action_dir,
                    &action_repo,
                    &action_ref,
                    &meta,
                    &raw_inputs,
                    &step_env,
                    &mut step_outputs,
                )?
            }
            other => {
                return Err(format!("unsupported step reference type: {other}"));
            }
        };

        let (outcome, conclusion) = if self.cancel.is_cancelled() && exit_code != 0 {
            self.job_status = JobStatus::Cancelled;
            ("cancelled".to_string(), "cancelled".to_string())
        } else if exit_code == 0 {
            ("success".to_string(), "success".to_string())
        } else if continue_on_error {
            ("failure".to_string(), "success".to_string())
        } else {
            if self.job_status == JobStatus::Running {
                self.job_status = JobStatus::Failed;
            }
            ("failure".to_string(), "failure".to_string())
        };

        self.step_results.insert(
            step.context_name.clone(),
            StepResultRecord {
                outcome,
                conclusion,
                outputs: step_outputs,
            },
        );
        Ok(())
    }

    fn resolve_step_action_dir(
        &self,
        reference: &StepReference,
    ) -> Result<(PathBuf, String, String), String> {
        let repo_type = reference.repository_type.as_deref().unwrap_or("");
        if repo_type.eq_ignore_ascii_case("self") {
            let rel = reference
                .path
                .as_deref()
                .ok_or_else(|| "local action missing path".to_string())?;
            let clean = clean_relative_path(rel)?;
            Ok((self.workspace_dir.join(clean), String::new(), String::new()))
        } else if repo_type.eq_ignore_ascii_case("GitHub") {
            let name = reference
                .name
                .as_deref()
                .ok_or_else(|| "remote action missing name".to_string())?;
            let git_ref = reference
                .git_ref
                .as_deref()
                .ok_or_else(|| "remote action missing ref".to_string())?;
            let mut dir = self.remote_action_root(name, git_ref)?;
            if let Some(sub) = reference.path.as_deref().filter(|s| !s.is_empty()) {
                dir = dir.join(clean_relative_path(sub)?);
            }
            Ok((dir, name.to_string(), git_ref.to_string()))
        } else {
            Err(format!("unsupported action repositoryType: {repo_type}"))
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn run_action(
        &mut self,
        step_context_name: &str,
        action_dir: &Path,
        action_repo: &str,
        action_ref: &str,
        meta: &ActionMetadata,
        provided_inputs: &BTreeMap<String, String>,
        step_env: &BTreeMap<String, String>,
        step_outputs: &mut BTreeMap<String, String>,
    ) -> Result<i32, String> {
        // Resolve action inputs: explicit caller values first, then action.yml defaults evaluated
        // against the job context (e.g. `${{ github.repository }}`, `${{ github.token }}`).
        let eval_ctx = self.build_eval_context(None, None);
        let mut resolved_inputs = BTreeMap::new();
        for (name, def) in &meta.inputs {
            if let Some(v) = find_case_insensitive(provided_inputs, name) {
                resolved_inputs.insert(name.clone(), v.clone());
            } else if let Some(def_str) = &def.default {
                let evaluated = expr::eval_template_str(def_str, &eval_ctx)?;
                resolved_inputs.insert(name.clone(), evaluated);
            }
        }
        // Preserve any extra caller inputs not declared in action.yml.
        for (k, v) in provided_inputs {
            if find_case_insensitive(&resolved_inputs, k).is_none() {
                resolved_inputs.insert(k.clone(), v.clone());
            }
        }

        match &meta.runs {
            ActionRuns::Node {
                pre,
                pre_if,
                main,
                post,
                post_if,
                ..
            } => {
                let mut action_state = BTreeMap::new();
                if let Some(pre_entry) = pre {
                    let cond = pre_if.as_deref().unwrap_or("always()");
                    let ctx = self.build_eval_context(None, None);
                    if expr::eval_condition(cond, &ctx)? {
                        let code = self.run_node_entry(
                            step_context_name,
                            action_dir,
                            pre_entry,
                            action_repo,
                            action_ref,
                            &resolved_inputs,
                            step_env,
                            &mut action_state,
                            step_outputs,
                        )?;
                        if code != 0 {
                            return Ok(code);
                        }
                    }
                }

                let code = self.run_node_entry(
                    step_context_name,
                    action_dir,
                    main,
                    action_repo,
                    action_ref,
                    &resolved_inputs,
                    step_env,
                    &mut action_state,
                    step_outputs,
                )?;

                if let Some(post_entry) = post {
                    self.post_stack.push(PostHook {
                        step_context_name: step_context_name.to_string(),
                        action_dir: action_dir.to_path_buf(),
                        entry: post_entry.clone(),
                        post_if: post_if.clone().unwrap_or_else(|| "always()".to_string()),
                        action_repository: action_repo.to_string(),
                        action_ref: action_ref.to_string(),
                        inputs: resolved_inputs,
                        step_env: step_env.clone(),
                        state: action_state,
                    });
                }

                Ok(code)
            }
            ActionRuns::Composite { steps } => {
                let mut comp_steps: BTreeMap<String, StepResultRecord> = BTreeMap::new();
                let mut comp_status = JobStatus::Running;
                let mut final_code = 0;

                for (idx, cstep) in steps.iter().enumerate() {
                    let cstep_id = cstep
                        .id
                        .clone()
                        .unwrap_or_else(|| format!("__composite_{idx}"));
                    let mut ctx = self.build_eval_context(Some(&resolved_inputs), Some(&comp_steps));
                    if comp_status != JobStatus::Running {
                        ctx.job_status = comp_status;
                    }
                    let cond = cstep.if_expr.as_deref().unwrap_or("success()");
                    if !expr::eval_condition(cond, &ctx)? {
                        comp_steps.insert(
                            cstep_id,
                            StepResultRecord {
                                outcome: "skipped".into(),
                                conclusion: "skipped".into(),
                                outputs: BTreeMap::new(),
                            },
                        );
                        continue;
                    }

                    let mut merged_env = step_env.clone();
                    for (ek, ev) in &cstep.env {
                        merged_env.insert(ek.clone(), expr::eval_template_str(ev, &ctx)?);
                    }
                    merged_env.insert(
                        "GITHUB_ACTION_PATH".into(),
                        action_dir.to_string_lossy().to_string(),
                    );

                    let mut cstep_outputs = BTreeMap::new();
                    let code = if let Some(run_tpl) = &cstep.run {
                        let script = expr::eval_template_str(run_tpl, &ctx)?;
                        let shell = match &cstep.shell {
                            Some(s) => Some(expr::eval_template_str(s, &ctx)?),
                            None => None,
                        };
                        let wd = match &cstep.working_directory {
                            Some(w) => Some(expr::eval_template_str(w, &ctx)?),
                            None => None,
                        };
                        self.run_script_step(
                            &cstep_id,
                            &script,
                            shell.as_deref(),
                            wd.as_deref(),
                            &merged_env,
                            &mut cstep_outputs,
                        )?
                    } else if let Some(uses_str) = &cstep.uses {
                        let nested_ref = parse_uses_reference(uses_str)?;
                        let (nested_dir, nested_repo, nested_git_ref) =
                            self.resolve_step_action_dir(&nested_ref)?;
                        let nested_meta = action::load_action_metadata(&nested_dir)
                            .map_err(|e| format!("load nested action: {e}"))?;
                        let mut nested_inputs = BTreeMap::new();
                        for (wk, wv) in &cstep.with {
                            nested_inputs.insert(wk.clone(), expr::eval_template_str(wv, &ctx)?);
                        }
                        self.run_action(
                            &cstep_id,
                            &nested_dir,
                            &nested_repo,
                            &nested_git_ref,
                            &nested_meta,
                            &nested_inputs,
                            &merged_env,
                            &mut cstep_outputs,
                        )?
                    } else {
                        return Err(format!("composite step '{cstep_id}' has neither run nor uses"));
                    };

                    let coe = match &cstep.continue_on_error {
                        Some(s) => expr::eval_template_str(s, &ctx)?
                            .eq_ignore_ascii_case("true"),
                        None => false,
                    };
                    let (outcome, conclusion) = if self.cancel.is_cancelled() && code != 0 {
                        comp_status = JobStatus::Cancelled;
                        final_code = code;
                        ("cancelled".into(), "cancelled".into())
                    } else if code == 0 {
                        ("success".into(), "success".into())
                    } else if coe {
                        ("failure".into(), "success".into())
                    } else {
                        comp_status = JobStatus::Failed;
                        final_code = code;
                        ("failure".into(), "failure".into())
                    };
                    comp_steps.insert(
                        cstep_id,
                        StepResultRecord {
                            outcome,
                            conclusion,
                            outputs: cstep_outputs,
                        },
                    );
                }

                // Evaluate composite action's declared outputs.
                let out_ctx = self.build_eval_context(Some(&resolved_inputs), Some(&comp_steps));
                for (out_name, def) in &meta.outputs {
                    if let Some(val_tpl) = &def.value {
                        let evaluated = expr::eval_template_str(val_tpl, &out_ctx)?;
                        step_outputs.insert(out_name.clone(), evaluated);
                    }
                }
                Ok(final_code)
            }
        }
    }

    fn execute_post_hook(&mut self, hook: &PostHook) -> Result<(), String> {
        let ctx = self.build_eval_context(None, None);
        if !expr::eval_condition(&hook.post_if, &ctx)? {
            return Ok(());
        }
        let mut state = hook.state.clone();
        let mut outputs = BTreeMap::new();
        let code = self.run_node_entry(
            &hook.step_context_name,
            &hook.action_dir,
            &hook.entry,
            &hook.action_repository,
            &hook.action_ref,
            &hook.inputs,
            &hook.step_env,
            &mut state,
            &mut outputs,
        )?;
        if code != 0 && self.job_status == JobStatus::Running {
            self.job_status = JobStatus::Failed;
        }
        Ok(())
    }

    fn run_script_step(
        &mut self,
        step_action_name: &str,
        script: &str,
        shell: Option<&str>,
        working_directory: Option<&str>,
        step_env: &BTreeMap<String, String>,
        step_outputs: &mut BTreeMap<String, String>,
    ) -> Result<i32, String> {
        let flags: &[&str] = match shell.map(str::trim) {
            None | Some("") => &["-e"],
            Some("bash") => &["--noprofile", "--norc", "-e", "-o", "pipefail"],
            Some(other) => return Err(format!("unsupported shell: {other}")),
        };

        let script_path = self.temp_dir.join(format!("{}.sh", Uuid::new_v4()));
        {
            let mut f = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&script_path)
                .map_err(|e| format!("create script file: {e}"))?;
            f.write_all(script.as_bytes())
                .map_err(|e| format!("write script file: {e}"))?;
        }

        let cmd_files = StepCommandFiles::create(&self.temp_dir)
            .map_err(|e| format!("create command files: {e}"))?;
        let cwd = self.resolve_working_directory(working_directory)?;
        let env_map = self.build_step_env(
            step_action_name,
            None,
            "",
            "",
            step_env,
            &cmd_files,
            false,
            None,
            None,
        );

        let mut args: Vec<String> = flags.iter().map(|s| (*s).to_string()).collect();
        args.push(script_path.to_string_lossy().to_string());

        let mut state_sink = BTreeMap::new();
        let code = self.spawn_and_collect(
            &self.bash_bin.clone(),
            &args,
            &cwd,
            &env_map,
            &cmd_files,
            step_outputs,
            &mut state_sink,
        )?;
        let _ = fs::remove_file(&script_path);
        Ok(code)
    }

    #[allow(clippy::too_many_arguments)]
    fn run_node_entry(
        &mut self,
        step_action_name: &str,
        action_dir: &Path,
        entry: &str,
        action_repo: &str,
        action_ref: &str,
        inputs: &BTreeMap<String, String>,
        step_env: &BTreeMap<String, String>,
        action_state: &mut BTreeMap<String, String>,
        step_outputs: &mut BTreeMap<String, String>,
    ) -> Result<i32, String> {
        let entry_rel = clean_relative_path(entry)?;
        let entry_path = action_dir.join(entry_rel);
        let cmd_files = StepCommandFiles::create(&self.temp_dir)
            .map_err(|e| format!("create command files: {e}"))?;
        let env_map = self.build_step_env(
            step_action_name,
            Some(action_dir),
            action_repo,
            action_ref,
            step_env,
            &cmd_files,
            true,
            Some(inputs),
            Some(action_state),
        );
        let args = vec![entry_path.to_string_lossy().to_string()];
        let cwd = self.workspace_dir.clone();
        self.spawn_and_collect(
            &self.node_bin.clone(),
            &args,
            &cwd,
            &env_map,
            &cmd_files,
            step_outputs,
            action_state,
        )
    }

    fn resolve_working_directory(&self, wd: Option<&str>) -> Result<PathBuf, String> {
        match wd.map(str::trim) {
            None | Some("") => Ok(self.workspace_dir.clone()),
            Some(raw) => {
                let p = Path::new(raw);
                if p.is_absolute() {
                    Ok(p.to_path_buf())
                } else {
                    Ok(self.workspace_dir.join(clean_relative_path(raw)?))
                }
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn build_step_env(
        &self,
        step_action_name: &str,
        action_dir: Option<&Path>,
        action_repo: &str,
        action_ref: &str,
        step_env: &BTreeMap<String, String>,
        cmd_files: &StepCommandFiles,
        is_node: bool,
        inputs: Option<&BTreeMap<String, String>>,
        action_state: Option<&BTreeMap<String, String>>,
    ) -> BTreeMap<String, String> {
        let mut out = BTreeMap::new();
        // Inherit safe base process env (PATH, HOME, LANG).
        for key in ["PATH", "HOME", "LANG"] {
            if let Ok(val) = env::var(key) {
                out.insert(key.to_string(), val);
            }
        }
        out.insert("CI".into(), "true".into());
        out.insert("GITHUB_ACTIONS".into(), "true".into());

        // Export allowlisted github.* context values as GITHUB_*.
        const GITHUB_ENV_ALLOWLIST: &[&str] = &[
            "action_path",
            "action_ref",
            "action_repository",
            "action",
            "actor",
            "actor_id",
            "api_url",
            "base_ref",
            "event_name",
            "event_path",
            "graphql_url",
            "head_ref",
            "job",
            "ref_name",
            "ref_protected",
            "ref_type",
            "ref",
            "repository",
            "repository_id",
            "repository_owner",
            "repository_owner_id",
            "retention_days",
            "run_attempt",
            "run_id",
            "run_number",
            "server_url",
            "sha",
            "triggering_actor",
            "workflow",
            "workflow_ref",
            "workflow_sha",
            "workspace",
        ];
        for (k, v) in &self.github_ctx {
            let lower = k.to_ascii_lowercase();
            if GITHUB_ENV_ALLOWLIST.contains(&lower.as_str()) {
                match v {
                    Value::String(s) => {
                        out.insert(format!("GITHUB_{}", lower.to_ascii_uppercase()), s.clone());
                    }
                    Value::Bool(b) => {
                        out.insert(
                            format!("GITHUB_{}", lower.to_ascii_uppercase()),
                            if *b { "true" } else { "false" }.to_string(),
                        );
                    }
                    _ => {}
                }
            }
        }

        out.insert("GITHUB_ACTION".into(), step_action_name.to_string());
        out.insert(
            "GITHUB_ACTION_PATH".into(),
            action_dir
                .map(|p| p.to_string_lossy().to_string())
                .unwrap_or_default(),
        );
        out.insert("GITHUB_ACTION_REPOSITORY".into(), action_repo.to_string());
        out.insert("GITHUB_ACTION_REF".into(), action_ref.to_string());
        out.insert(
            "GITHUB_ENV".into(),
            cmd_files.env_file.to_string_lossy().to_string(),
        );
        out.insert(
            "GITHUB_PATH".into(),
            cmd_files.path_file.to_string_lossy().to_string(),
        );
        out.insert(
            "GITHUB_OUTPUT".into(),
            cmd_files.output_file.to_string_lossy().to_string(),
        );
        out.insert(
            "GITHUB_STATE".into(),
            cmd_files.state_file.to_string_lossy().to_string(),
        );
        out.insert(
            "GITHUB_STEP_SUMMARY".into(),
            cmd_files.summary_file.to_string_lossy().to_string(),
        );

        for (k, v) in &self.runner_ctx {
            if let Value::String(s) = v {
                out.insert(format!("RUNNER_{}", k.to_ascii_uppercase()), s.clone());
            }
        }

        // Apply job env, then step env.
        for (k, v) in &self.job_env {
            out.insert(k.clone(), v.clone());
        }
        for (k, v) in step_env {
            out.insert(k.clone(), v.clone());
        }

        // Prepend accumulated GITHUB_PATH entries (newest first).
        if !self.prepend_paths.is_empty() {
            let mut prefix: Vec<&str> = self.prepend_paths.iter().rev().map(String::as_str).collect();
            if let Some(existing) = out.get("PATH") {
                if !existing.is_empty() {
                    prefix.push(existing.as_str());
                }
            }
            out.insert("PATH".into(), prefix.join(":"));
        }

        // Node actions receive Actions runtime URLs/token, INPUT_*, and STATE_*.
        if is_node {
            out.insert("ACTIONS_RUNTIME_URL".into(), self.runtime.runtime_url.clone());
            out.insert(
                "ACTIONS_RUNTIME_TOKEN".into(),
                self.runtime.runtime_token.clone(),
            );
            if let Some(ref url) = self.runtime.cache_url {
                out.insert("ACTIONS_CACHE_URL".into(), url.clone());
            }
            if let Some(ref url) = self.runtime.results_url {
                out.insert("ACTIONS_RESULTS_URL".into(), url.clone());
            }
            if self.runtime.cache_service_v2 {
                out.insert("ACTIONS_CACHE_SERVICE_V2".into(), "True".into());
            }
            if let Some(inp) = inputs {
                for (k, v) in inp {
                    let env_key = format!("INPUT_{}", k.replace(' ', "_").to_ascii_uppercase());
                    out.insert(env_key, v.clone());
                }
            }
            if let Some(st) = action_state {
                for (k, v) in st {
                    out.insert(format!("STATE_{k}"), v.clone());
                }
            }
        }

        out
    }

    #[allow(clippy::too_many_arguments)]
    fn spawn_and_collect(
        &mut self,
        program: &Path,
        args: &[String],
        cwd: &Path,
        env_map: &BTreeMap<String, String>,
        cmd_files: &StepCommandFiles,
        step_outputs: &mut BTreeMap<String, String>,
        action_state: &mut BTreeMap<String, String>,
    ) -> Result<i32, String> {
        let mut cmd = Command::new(program);
        cmd.args(args)
            .current_dir(cwd)
            .env_clear()
            .envs(env_map)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        self.cancel.begin_step();
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("spawn {}: {e}", program.display()))?;
        let pid = child.id();
        self.cancel.set_active_child(pid);

        let stdout = child.stdout.take();
        let stderr = child.stderr.take();

        let out_masker = self.masker.clone();
        let out_thread = thread::spawn(move || {
            let mut wf_state = WorkflowCommandState::default();
            if let Some(pipe) = stdout {
                let reader = BufReader::new(pipe);
                for line_res in reader.lines() {
                    match line_res {
                        Ok(line) => {
                            let prev_masks = wf_state.masks.len();
                            let suppressed = wf_state.process_line(&line);
                            if wf_state.masks.len() > prev_masks {
                                if let Ok(mut m) = out_masker.lock() {
                                    for secret in &wf_state.masks[prev_masks..] {
                                        m.add(secret);
                                    }
                                }
                            }
                            if !suppressed {
                                let safe = out_masker
                                    .lock()
                                    .map(|m| m.mask(&line))
                                    .unwrap_or_else(|_| String::new());
                                println!("{safe}");
                            }
                        }
                        Err(_) => break,
                    }
                }
            }
            wf_state
        });

        let err_masker = self.masker.clone();
        let err_thread = thread::spawn(move || {
            if let Some(pipe) = stderr {
                let reader = BufReader::new(pipe);
                for line_res in reader.lines() {
                    match line_res {
                        Ok(line) => {
                            let safe = err_masker
                                .lock()
                                .map(|m| m.mask(&line))
                                .unwrap_or_else(|_| String::new());
                            eprintln!("{safe}");
                        }
                        Err(_) => break,
                    }
                }
            }
        });

        // Wait for child while enforcing a bounded SIGTERM escalation if cancel was requested.
        let mut cancel_started: Option<Instant> = None;
        let mut term_sent = false;
        let status = loop {
            match child.try_wait() {
                Ok(Some(st)) => break st,
                Ok(None) => {
                    if self.cancel.is_step_cancelled() {
                        let started = *cancel_started.get_or_insert_with(Instant::now);
                        if !term_sent && started.elapsed() >= CANCEL_GRACE {
                            let _ = posix::send_sigterm(pid);
                            term_sent = true;
                        }
                    }
                    thread::sleep(Duration::from_millis(25));
                }
                Err(e) => {
                    self.cancel.clear_active_child();
                    return Err(format!("wait child: {e}"));
                }
            }
        };
        self.cancel.clear_active_child();

        let wf_state = out_thread.join().unwrap_or_default();
        let _ = err_thread.join();

        // Apply stdout workflow commands first, then file commands (matching Runner.Worker order).
        for (k, v) in wf_state.outputs {
            step_outputs.insert(k, v);
        }
        for (k, v) in wf_state.states {
            action_state.insert(k, v);
        }
        for (k, v) in wf_state.envs {
            self.job_env.insert(k, v);
        }
        for p in wf_state.paths {
            self.prepend_paths.push(p);
        }

        self.apply_command_files(cmd_files, step_outputs, action_state)?;

        Ok(status.code().unwrap_or(1))
    }

    fn apply_command_files(
        &mut self,
        cmd_files: &StepCommandFiles,
        step_outputs: &mut BTreeMap<String, String>,
        action_state: &mut BTreeMap<String, String>,
    ) -> Result<(), String> {
        let read_opt = |p: &Path| -> Result<String, String> {
            match fs::read_to_string(p) {
                Ok(s) => Ok(s),
                Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(String::new()),
                Err(e) => Err(format!("read {}: {e}", p.display())),
            }
        };

        let out_raw = read_opt(&cmd_files.output_file)?;
        for (k, v) in cmdfiles::parse_kv_file(&out_raw).map_err(|e| e.to_string())? {
            step_outputs.insert(k, v);
        }

        let state_raw = read_opt(&cmd_files.state_file)?;
        for (k, v) in cmdfiles::parse_kv_file(&state_raw).map_err(|e| e.to_string())? {
            action_state.insert(k, v);
        }

        let env_raw = read_opt(&cmd_files.env_file)?;
        for (k, v) in cmdfiles::parse_kv_file(&env_raw).map_err(|e| e.to_string())? {
            self.job_env.insert(k, v);
        }

        let path_raw = read_opt(&cmd_files.path_file)?;
        for p in cmdfiles::parse_path_file(&path_raw) {
            self.prepend_paths.push(p);
        }
        Ok(())
    }

    fn evaluate_job_outputs(&self, job: &JobRequest) -> BTreeMap<String, JsonValue> {
        let mut out = BTreeMap::new();
        if let Some(tok) = &job.job_outputs {
            let ctx = self.build_eval_context(None, None);
            if let Ok(Value::Object(pairs)) = expr::eval_template_token(tok, &ctx) {
                for (k, v) in pairs {
                    out.insert(
                        k,
                        json!({ "value": v.to_coerced_string(), "isSecret": false }),
                    );
                }
            }
        }
        out
    }

    fn send_complete_job(
        &self,
        job: &JobRequest,
        conclusion: &str,
        outputs: BTreeMap<String, JsonValue>,
    ) -> Result<(), String> {
        let url = format!("{}completejob", self.runtime.run_service_url);
        let payload = json!({
            "planId": job.plan.plan_id,
            "jobId": job.job_id,
            "conclusion": conclusion,
            "outputs": outputs,
        });
        let body = serde_json::to_vec(&payload)
            .map_err(|e| format!("serialize completejob: {e}"))?;
        let resp = http::post_json(&url, Some(&self.runtime.runtime_token), &body)
            .map_err(|e| format!("POST completejob: {e}"))?;
        if resp.status != 200 {
            return Err(format!("completejob returned HTTP {}", resp.status));
        }
        Ok(())
    }
}

fn find_in_path(binary: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(binary);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn origin_of(url: &str) -> Result<String, String> {
    let rest = url
        .strip_prefix("http://")
        .ok_or_else(|| format!("expected http:// URL, got: {url}"))?;
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() {
        return Err(format!("missing authority in URL: {url}"));
    }
    Ok(format!("http://{authority}"))
}

fn is_safe_segment(seg: &str) -> bool {
    !seg.is_empty()
        && seg != "."
        && seg != ".."
        && seg
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn clean_relative_path(raw: &str) -> Result<PathBuf, String> {
    let mut out = PathBuf::new();
    for comp in Path::new(raw).components() {
        match comp {
            Component::CurDir => {}
            Component::Normal(s) => out.push(s),
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(format!("unsafe relative path: {raw}"));
            }
        }
    }
    if out.as_os_str().is_empty() {
        return Err(format!("empty relative path: {raw}"));
    }
    Ok(out)
}

fn find_case_insensitive<'a>(
    map: &'a BTreeMap<String, String>,
    key: &str,
) -> Option<&'a String> {
    map.iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(key))
        .map(|(_, v)| v)
}

fn parse_uses_reference(uses: &str) -> Result<StepReference, String> {
    let trimmed = uses.trim();
    if trimmed.starts_with("./") {
        return Ok(StepReference {
            kind: "repository".into(),
            repository_type: Some("self".into()),
            name: None,
            git_ref: None,
            path: Some(trimmed.to_string()),
        });
    }
    let (name_and_path, git_ref) = trimmed
        .split_once('@')
        .ok_or_else(|| format!("invalid uses reference (missing @ref): {trimmed}"))?;
    let parts: Vec<&str> = name_and_path.split('/').collect();
    if parts.len() < 2 {
        return Err(format!("invalid uses reference: {trimmed}"));
    }
    let repo = format!("{}/{}", parts[0], parts[1]);
    let subpath = if parts.len() > 2 {
        Some(parts[2..].join("/"))
    } else {
        None
    };
    Ok(StepReference {
        kind: "repository".into(),
        repository_type: Some("GitHub".into()),
        name: Some(repo),
        git_ref: Some(git_ref.to_string()),
        path: subpath,
    })
}
