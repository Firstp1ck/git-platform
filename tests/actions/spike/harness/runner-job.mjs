// Compile one parsed workflow job into the pinned runner's job message.
//
// Usage: node runner-job.mjs <node_modules> <spec.json>
//
// spec.json: { workflow, job, event, eventName, repository, sha, ref,
//              serviceUrl, inputs?, matrix?, needs?, runId?, workspace? }
//
// The pinned @actions/workflow-parser parses and converts the workflow; its
// template tokens serialize in the same JSON form the runner reads
// (TemplateTokenJsonConverter). The converter drops some step keys (with,
// shell, working-directory, timeout-minutes), so those come from the raw
// parsed step mapping. Expressions stay unevaluated: the runner evaluates
// step conditions, env and inputs itself. Prints the message JSON.
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { basename, join } from "node:path";
import { pathToFileURL } from "node:url";
import { createHash } from "node:crypto";

const [modulesDir, specPath] = process.argv.slice(2);
registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".json")) return nextLoad(url, { ...context, importAttributes: { type: "json" } });
    return nextLoad(url, context);
  },
});
const wp = await import(pathToFileURL(join(modulesDir, "@actions/workflow-parser/dist/index.js")).href);
const spec = JSON.parse(readFileSync(specPath, "utf8"));

// Deterministic identifiers keep repeated compiles byte-identical.
function guid(label) {
  const h = createHash("sha256").update(`gp-m0:${spec.runId ?? 1}:${label}`).digest("hex");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20, 32)}`;
}

function ctx(value) {
  if (value === null || value === undefined) return null;
  if (Array.isArray(value)) return { t: 1, a: value.map(ctx) };
  if (typeof value === "object") return { t: 2, d: Object.entries(value).map(([k, v]) => ({ k, v: ctx(v) })) };
  return value;
}

const content = readFileSync(spec.workflow, "utf8");
const parsed = wp.parseWorkflow({ name: basename(spec.workflow), content }, new wp.NoOperationTraceWriter());
const errors = parsed.context.errors.getErrors().map((e) => e.message);
if (errors.length) throw new Error(`parse errors: ${errors.join("; ")}`);
const template = await wp.convertWorkflowTemplate(parsed.context, parsed.value, undefined, { errorPolicy: 0 });
const job = template.jobs.find((j) => j.id.value === spec.job);
if (!job) throw new Error(`job ${spec.job} not found`);

function rawJobSteps() {
  const root = parsed.value;
  const jobs = [...root].find((p) => p.key.toString() === "jobs").value;
  const raw = [...jobs].find((p) => p.key.toString() === spec.job).value;
  return [...[...raw].find((p) => p.key.toString() === "steps").value];
}
const rawSteps = rawJobSteps();
const rawKey = (mapping, key) => [...mapping].find((p) => p.key.toString() === key)?.value;

function inputsMapping(pairs) {
  return { type: 2, map: pairs.filter(([, v]) => v !== undefined).map(([k, v]) => ({ Key: k, Value: v })) };
}

const steps = job.steps.map((step, index) => {
  const raw = rawSteps[index];
  const contextName = step.id;
  const base = {
    type: "action",
    id: guid(`step:${index}:${contextName}`),
    name: contextName,
    contextName,
    enabled: true,
    condition: step.if.expr,
  };
  if (step.name) base.displayNameToken = step.name;
  if (step.env) base.environment = step.env;
  const coe = rawKey(raw, "continue-on-error");
  if (coe) base.continueOnError = coe;
  const tmo = rawKey(raw, "timeout-minutes");
  if (tmo) base.timeoutInMinutes = tmo;
  if ("run" in step) {
    base.reference = { type: "script" };
    base.inputs = inputsMapping([
      ["script", step.run],
      ["shell", rawKey(raw, "shell")],
      ["workingDirectory", rawKey(raw, "working-directory")],
    ]);
    if (!step.name) base.displayNameToken = `Run ${step.run.toString().split("\n")[0]}`;
    return base;
  }
  const uses = step.uses.value;
  if (uses.startsWith("./")) {
    base.reference = { type: "repository", repositoryType: "self", path: uses };
  } else {
    const [nameWithPath, ref] = uses.split("@");
    const [owner, repo, ...path] = nameWithPath.split("/");
    base.reference = { type: "repository", repositoryType: "GitHub", name: `${owner}/${repo}`, ref };
    if (path.length) base.reference.path = path.join("/");
  }
  const withMap = rawKey(raw, "with");
  base.inputs = withMap ?? inputsMapping([]);
  if (!step.name) base.displayNameToken = `Run ${uses}`;
  return base;
});

const event = spec.event ?? {};
const owner = spec.repository.split("/")[0];
const github = {
  repository: spec.repository,
  repository_owner: owner,
  sha: spec.sha,
  ref: spec.ref,
  event_name: spec.eventName,
  event,
  server_url: spec.serverUrl ?? spec.serviceUrl.replace(/\/$/, ""),
  api_url: `${spec.serviceUrl}api`,
  graphql_url: `${spec.serviceUrl}graphql`,
  run_id: String(spec.runId ?? 1),
  run_number: "1",
  run_attempt: "1",
  job: spec.job,
  workflow: basename(spec.workflow),
  workflow_ref: `${spec.repository}/.github/workflows/${basename(spec.workflow)}@${spec.ref}`,
  actor: "m0-fixture",
  triggering_actor: "m0-fixture",
  retention_days: "1",
  action: "",
};
const contextData = { github: ctx(github), inputs: ctx(spec.inputs ?? null), needs: ctx(spec.needs ?? {}) };
// The runner expands an action's input defaults only when every context the
// action schema allows (github, strategy, matrix, job, runner) is present, so
// strategy and matrix are always sent, matrix as null outside a matrix job.
contextData.matrix = spec.matrix ? ctx(spec.matrix) : null;
contextData.strategy = ctx({ "fail-fast": true, "job-index": spec.jobIndex ?? 0, "job-total": spec.jobTotal ?? 1, "max-parallel": spec.jobTotal ?? 1 });

const jobId = guid(`job:${spec.job}:${JSON.stringify(spec.matrix ?? null)}`);
const planId = guid("plan");
// The artifact and cache clients decode (never verify) the runtime token to
// find their run and job backend IDs in the Actions.Results scope. This is an
// unsigned fixture token, not a credential.
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const token = `${b64({ typ: "JWT", alg: "none" })}.${b64({
  scp: `Actions.GenericRead:${planId} Actions.Results:${planId}:${jobId}`,
  iss: "m0-fixture", nbf: 1797120000, exp: 1797206400,
})}.m0-fixture-unsigned`;
const variables = {
  "system.github.token": { value: token, isSecret: true },
  "system.github.job": { value: spec.job },
  "system.runner.lowdiskspacethreshold": { value: "100" },
  "system.github.launch_endpoint": { value: `${spec.serviceUrl}launch/` },
  "system.github.results_endpoint": { value: "" },
  "DistributedTask.NewActionMetadata": { value: "true" },
  actions_uses_cache_service_v2: { value: "true" },
};

const message = {
  messageType: "RunnerJobRequest",
  plan: { scopeIdentifier: guid("scope"), planType: "actions", version: 1, planId },
  timeline: { id: guid("timeline") },
  jobId,
  jobDisplayName: job.name?.toString() ?? spec.job,
  jobName: spec.job,
  requestId: spec.runId ?? 1,
  lockedUntil: "0001-01-01T00:00:00",
  resources: {
    endpoints: [{
      name: "SystemVssConnection",
      url: `${spec.serviceUrl}run/`,
      authorization: { scheme: "OAuth", parameters: { AccessToken: token } },
      data: { CacheServerUrl: spec.serviceUrl, ResultsServiceUrl: spec.serviceUrl },
    }],
    repositories: [],
    containers: [],
  },
  contextData,
  variables,
  steps,
  fileTable: [`.github/workflows/${basename(spec.workflow)}`],
  workspace: {},
  mask: [],
};
if (job.env) message.environmentVariables = [job.env];
if (template.env) message.environmentVariables = [template.env, ...(message.environmentVariables ?? [])];
if (job.outputs) message.jobOutputs = job.outputs;
process.stdout.write(JSON.stringify(message, null, 1) + "\n");
