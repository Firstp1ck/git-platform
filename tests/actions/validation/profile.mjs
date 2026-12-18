// Explicit static profile for offline workflow and action validation.
//
// The pinned parser accepts the whole GitHub schema. This walk names every
// key and value outside the agreed local subset as unsupported, collects
// literal `uses` references, and checks job dependencies. It runs on the
// guarded yaml AST, so it also covers jobs whose conditions are false, and
// it never evaluates expressions or repository content.
import { isMap, isScalar, isSeq } from "yaml";
import { deref, joinPath } from "./yaml.mjs";

const set = (...xs) => new Set(xs);

// allowed: inside the profile. known: valid GitHub syntax outside it, so it
// can be named unsupported even when the GitHub parser did not run.
const WORKFLOW = { allowed: set("name", "run-name", "on", "env", "jobs", "concurrency"), known: set("permissions", "defaults") };
const JOB_KNOWN = set("permissions", "timeout-minutes", "environment", "services", "container",
  "continue-on-error", "defaults", "secrets", "snapshot");
const JOB = { allowed: set("name", "runs-on", "needs", "outputs", "if", "strategy", "steps", "env", "continue-on-error", "concurrency"), known: JOB_KNOWN };
const CALL_JOB_KNOWN = new Set([...JOB_KNOWN, "concurrency"]);
const CALL_JOB = { allowed: set("name", "uses", "with", "secrets", "needs", "if", "strategy"), known: CALL_JOB_KNOWN };
const STRATEGY = { allowed: set("matrix", "fail-fast", "max-parallel"), known: set() };
const STEP = { allowed: set("id", "if", "name", "uses", "run", "working-directory", "shell", "with", "env", "continue-on-error", "timeout-minutes"), known: set() };
const COMPOSITE_STEP = { allowed: set("id", "if", "name", "uses", "run", "shell", "working-directory", "with", "env", "continue-on-error"), known: set() };
const ACTION = { allowed: set("name", "author", "description", "inputs", "outputs", "runs", "branding"), known: set() };
const ACTION_INPUT = { allowed: set("description", "required", "default", "deprecationMessage"), known: set() };
const ACTION_OUTPUT = { allowed: set("description", "value"), known: set() };
const RUNS_NODE = { allowed: set("using", "main", "pre", "pre-if", "post", "post-if"), known: set() };
const RUNS_COMPOSITE = { allowed: set("using", "steps"), known: set() };
const DISPATCH_INPUT = { allowed: set("description", "required", "default", "type", "options"), known: set() };
const CALL_INPUT = { allowed: set("description", "required", "default", "type"), known: set() };
const CALL_OUTPUT = { allowed: set("description", "value"), known: set() };
const CALL_SECRET = { allowed: set("description", "required"), known: set() };
// A passed secret must name one caller secret, so the server can resolve it
// without evaluating anything; GitHub accepts any expression here.
const PASSED_SECRET = /^\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$/;
// The server stores passed names as secret names and bounds one call's mapping.
const SECRET_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
const MAX_PASSED_SECRETS = 200;

const EVENTS = set("push", "workflow_dispatch", "workflow_call");
const RUNNER_LABELS = set("ubuntu-latest");
const SHELLS = set("bash", "sh");
const NODE_RUNTIMES = set("node20", "node24");
const KNOWN_RUNTIMES = set("node12", "node16", "docker");
const DISPATCH_TYPES = set("string", "boolean", "number", "choice");
const CALL_TYPES = set("string", "boolean", "number");

/** Literal YAML type of a call input value; expressions are never evaluated. */
function literalType(node) {
  if (!isScalar(node) || node.value === null) return "other";
  if (typeof node.value === "string") return node.value.includes("${{") ? "expression" : "string";
  return typeof node.value === "boolean" || typeof node.value === "number" ? typeof node.value : "other";
}

/**
 * Walk one guarded document.
 *
 * Returns { diagnostics, references, callable, inputs, secrets }. Diagnostics lack
 * the file field; each unsupported key carries `known` so the caller can
 * drop keys whose validity only the GitHub parser can decide. inputs lists
 * the on.workflow_call input declarations as { name, required, type }, and
 * each workflow reference carries `with`: the supplied input names with
 * their key location and literal value type, or undefined when an
 * expression key or non-mapping hides them. secrets lists the
 * on.workflow_call secret declarations as { name, required }, and each
 * workflow reference carries `secrets`: "inherit", or the passed names with
 * their key location and caller source, or undefined when they cannot be
 * known statically.
 */
export function checkProfile(guard, kind, file) {
  const { doc, lineCounter } = guard;
  const diagnostics = [];
  const references = [];
  const at = (node) => {
    const p = lineCounter.linePos(node?.range?.[0] ?? 0);
    return { line: p.line, column: p.col };
  };
  const report = (node, path, kind_, code, reason, capability, known = true) =>
    diagnostics.push({ ...at(node), path, kind: kind_, code, reason, capability, known });
  const str = (node) => (isScalar(node) && typeof node.value === "string" ? node.value : undefined);
  // The parser already reports null where a string is required.
  const typedScalar = (node) => isScalar(node) && node.value !== null && typeof node.value !== "string";
  const entries = (map, path) => {
    if (!isMap(map)) return [];
    const out = [];
    for (const pair of map.items) {
      const name = str(pair.key);
      if (name === undefined || name === "") continue;
      out.push({ name, keyNode: pair.key, node: pair.value, value: deref(doc, pair.value), path: joinPath(path, name) });
    }
    return out;
  };
  const items = (seq, path) => (isSeq(seq) ? seq.items.map((n, i) => ({ value: deref(doc, n), node: n, path: `${path}[${i}]` })) : []);
  const gateKeys = (map, path, rules, code, area) => {
    const out = new Map();
    for (const e of entries(map, path)) {
      out.set(e.name, e);
      if (rules.allowed.has(e.name) || e.name.includes("${{")) continue;
      report(e.keyNode, e.path, "unsupported", code, `${area} key is outside the local static profile`, `${area}.${e.name}`, rules.known.has(e.name));
    }
    return out;
  };
  // Checks read the resolved value, but value diagnostics are located at
  // e.node: the alias site rather than its anchor when the value is aliased.
  // The pinned parser drops a non-string scalar where it expects a string,
  // so the type is checked here.
  const wrongType = (e) => report(e.node, e.path, "invalid", "invalid-type", "value has the wrong YAML type for this position", `${kind}.schema`);
  const literalUses = (e, refKind) => {
    if (typedScalar(e.value)) {
      wrongType(e);
      return undefined;
    }
    const ref = str(e.value);
    if (ref === undefined) return;
    if (ref.trim() === "") {
      report(e.node, e.path, "invalid", "invalid-value", "uses must name a reference", `${kind}.schema`);
      return;
    }
    if (ref.includes("${{")) {
      report(e.node, e.path, "unsupported", "dynamic-uses", "uses must be a literal reference in the local profile", "uses.literal");
      return;
    }
    const reference = { kind: refKind, ref, file, path: e.path, ...at(e.node) };
    references.push(reference);
    return reference;
  };
  // Supplied call inputs with the literal type of each value. The graph
  // compares them with the callee's declarations; values never leave here.
  // undefined means the names cannot be known statically, so no comparison.
  const callWith = (e) => {
    if (!e) return [];
    if (!isMap(e.value)) return undefined;
    const supplied = [];
    for (const input of entries(e.value, e.path)) {
      if (input.name.includes("${{")) return undefined;
      supplied.push({ name: input.name, path: input.path, ...at(input.keyNode), type: literalType(input.value) });
    }
    return supplied;
  };
  // Passed secrets: "inherit", or each key with the caller secret it names.
  // An absent key passes none, as on GitHub.
  const callSecrets = (e) => {
    if (!e) return [];
    if (str(e.value) === "inherit") return "inherit";
    if (!isMap(e.value)) return undefined;
    const passed = [];
    let known = true;
    const all = entries(e.value, e.path);
    if (all.length > MAX_PASSED_SECRETS) {
      report(e.node, e.path, "unsupported", "call-secrets-limit", `a call passes at most ${MAX_PASSED_SECRETS} secrets in the local profile`, "call.secrets");
      return undefined;
    }
    for (const secret of all) {
      if (secret.name.includes("${{")) known = false;
      else if (!SECRET_NAME.test(secret.name)) {
        report(secret.keyNode, secret.path, "unsupported", "call-secret-name", "a passed secret name holds letters, digits and underscores and does not start with a digit", "call.secrets");
        known = false;
        continue;
      }
      const match = PASSED_SECRET.exec(str(secret.value) ?? "");
      if (!match) {
        report(secret.node, secret.path, "unsupported", "call-secret-value", "a passed secret must be exactly ${{ secrets.NAME }} in the local profile", "call.secrets");
        known = false;
      } else if (match[1].toUpperCase() === "GITHUB_TOKEN") {
        report(secret.node, secret.path, "unsupported", "call-secret-token", "a called workflow reads the job token as github.token, not as a passed secret", "call.secrets");
        known = false;
      } else passed.push({ name: secret.name, path: secret.path, ...at(secret.keyNode), source: match[1] });
    }
    return known ? passed : undefined;
  };
  const gateShell = (e) => {
    const shell = str(e.value);
    if (shell === undefined || !SHELLS.has(shell))
      report(e.node, e.path, "unsupported", "shell", "only bash and sh shells are in the local profile", "step.shell");
  };
  // The schema accepts an empty sequence and an empty command, but neither
  // can run; a missing or non-sequence `steps` is left to the parser where
  // it already reports one.
  const gateSteps = (entry, rules, area) => {
    if (isSeq(entry.value) && entry.value.items.length === 0)
      report(entry.node, entry.path, "invalid", "no-steps", "steps must contain at least one step", `${kind}.schema`);
    for (const s of items(entry.value, entry.path)) {
      const keys = gateKeys(s.value, s.path, rules, "step-key", area);
      if (keys.has("uses")) literalUses(keys.get("uses"), "action");
      if (keys.has("shell")) gateShell(keys.get("shell"));
      const run = keys.get("run");
      if (run && (run.value?.value === null || str(run.value)?.trim() === ""))
        report(run.node, run.path, "invalid", "empty-run", "run must contain a command", `${kind}.schema`);
    }
  };

  const gateInputs = (map, path, rules, types, declared) => {
    for (const input of entries(map, path)) {
      const keys = gateKeys(input.value, input.path, rules, "input-key", "input");
      const type = keys.get("type");
      const t = type && str(type.value);
      if (type && t !== undefined && !types.has(t))
        report(type.node, type.path, "unsupported", "input-type", "input type is outside the local static profile", "input.type");
      const required = keys.get("required");
      declared?.push({ name: input.name, required: isScalar(required?.value) && required.value.value === true, type: t ?? null });
    }
  };
  const gateEventOptions = (name, value, path) => {
    for (const option of entries(value, path)) {
      if (name === "workflow_dispatch" && option.name === "inputs") gateInputs(option.value, option.path, DISPATCH_INPUT, DISPATCH_TYPES);
      else if (name === "workflow_call" && option.name === "inputs") gateInputs(option.value, option.path, CALL_INPUT, CALL_TYPES, inputs);
      else if (name === "workflow_call" && option.name === "outputs") {
        for (const out of entries(option.value, option.path)) gateKeys(out.value, out.path, CALL_OUTPUT, "output-key", "output");
      } else if (name === "workflow_call" && option.name === "secrets") {
        for (const secret of entries(option.value, option.path)) {
          const keys = gateKeys(secret.value, secret.path, CALL_SECRET, "secret-key", "secret");
          const required = keys.get("required");
          secrets.push({ name: secret.name, required: isScalar(required?.value) && required.value.value === true });
        }
      } else report(option.keyNode, option.path, "unsupported", "event-option", "event option is outside the local static profile", `event.${name}.${option.name}`);
    }
  };
  let callable = false;
  const inputs = [];
  const secrets = [];
  const gateEvent = (name, node, path) => {
    if (name === "workflow_call") callable = true;
    if (!EVENTS.has(name)) report(node, path, "unsupported", "event", "event is outside the local static profile", `event.${name}`);
  };
  const gateOn = (e) => {
    if ((isSeq(e.value) || isMap(e.value)) && e.value.items.length === 0)
      report(e.node, e.path, "invalid", "no-events", "workflow defines no triggering events", "workflow.on");
    const name = str(e.value);
    if (name !== undefined) gateEvent(name, e.node, e.path);
    else if (isSeq(e.value)) {
      for (const item of items(e.value, e.path)) {
        const n = str(item.value);
        if (n !== undefined) gateEvent(n, item.node, item.path);
      }
    } else {
      for (const ev of entries(e.value, e.path)) {
        gateEvent(ev.name, ev.keyNode, ev.path);
        if (EVENTS.has(ev.name)) gateEventOptions(ev.name, ev.value, ev.path);
      }
    }
  };

  const gateJob = (job) => {
    const isCall = isMap(job.value) && entries(job.value, job.path).some((x) => x.name === "uses");
    const keys = gateKeys(job.value, job.path, isCall ? CALL_JOB : JOB, "job-key", "job");
    if (isCall) {
      const reference = literalUses(keys.get("uses"), "workflow");
      if (reference) {
        reference.with = callWith(keys.get("with"));
        reference.secrets = callSecrets(keys.get("secrets"));
      }
    }
    const runsOn = keys.get("runs-on");
    if (runsOn) {
      const label = str(runsOn.value);
      if (label === undefined || !RUNNER_LABELS.has(label))
        report(runsOn.node, runsOn.path, "unsupported", "runner-label", "runner selection has no mapped local pool", "runner.label");
    }
    const strategy = keys.get("strategy");
    if (strategy) {
      gateKeys(strategy.value, strategy.path, STRATEGY, "strategy-key", "strategy");
    }
    if (keys.has("steps")) gateSteps(keys.get("steps"), STEP, "step");
    else if (!isCall && isMap(job.value)) report(job.keyNode, job.path, "invalid", "missing-key", "required key steps is missing", `${kind}.schema`);
  };

  const gateNeeds = (jobs, jobsEntry) => {
    const ids = new Set(jobs.map((j) => j.name));
    const edges = new Map();
    for (const job of jobs) {
      const list = [];
      const needs = entries(job.value, job.path).find((x) => x.name === "needs");
      if (needs) {
        const targets = isSeq(needs.value) ? items(needs.value, needs.path) : [{ value: needs.value, node: needs.node, path: needs.path }];
        for (const t of targets) {
          if (typedScalar(t.value)) {
            wrongType(t);
            continue;
          }
          const name = str(t.value);
          if (name === undefined) continue;
          if (!ids.has(name)) report(t.node, t.path, "invalid", "missing-needs", "needs names a job that is not defined in this workflow", "job.needs");
          else list.push({ name, node: t.node, path: t.path });
        }
      }
      edges.set(job.name, list);
    }
    // Tarjan's strongly connected components; an edge inside a component of
    // more than one job, or to itself, is part of a cycle.
    const indexOf = new Map();
    const low = new Map();
    const comp = new Map();
    const stack = [];
    let counter = 0;
    const strong = (v) => {
      indexOf.set(v, counter);
      low.set(v, counter++);
      stack.push(v);
      for (const { name: w } of edges.get(v)) {
        if (!indexOf.has(w)) {
          strong(w);
          low.set(v, Math.min(low.get(v), low.get(w)));
        } else if (!comp.has(w)) low.set(v, Math.min(low.get(v), indexOf.get(w)));
      }
      if (low.get(v) === indexOf.get(v)) {
        const members = [];
        let w;
        do {
          w = stack.pop();
          members.push(w);
        } while (w !== v);
        for (const m of members) comp.set(m, { id: v, size: members.length });
      }
    };
    for (const job of jobs) if (!indexOf.has(job.name)) strong(job.name);
    for (const job of jobs) {
      for (const edge of edges.get(job.name)) {
        const a = comp.get(job.name);
        if (edge.name === job.name || (a.size > 1 && a.id === comp.get(edge.name).id))
          report(edge.node, edge.path, "invalid", "needs-cycle", "needs creates a cycle in the job dependency graph", "job.needs");
      }
    }
    if (jobs.length === 0 && isMap(jobsEntry.value))
      report(jobsEntry.keyNode, jobsEntry.path, "invalid", "no-jobs", "workflow defines no jobs", "workflow.jobs");
  };

  // Template insert directives and expression keys change the document
  // shape at evaluation time, so no static result could cover them.
  const expressionKeys = (node, path) => {
    if (isSeq(node)) node.items.forEach((n, i) => expressionKeys(n, `${path}[${i}]`));
    else if (isMap(node)) {
      for (const pair of node.items) {
        const name = str(pair.key);
        if (name === undefined || name === "") continue;
        const childPath = joinPath(path, name);
        if (name.includes("${{"))
          report(pair.key, childPath, "unsupported", "expression-key", "expression keys and insert directives are outside the local static profile", "expression.keys");
        expressionKeys(pair.value, childPath);
      }
    }
  };
  expressionKeys(doc.contents, "$");

  const root = deref(doc, doc.contents);
  if (kind === "workflow") {
    const keys = gateKeys(root, "$", WORKFLOW, "workflow-key", "workflow");
    if (keys.has("on")) gateOn(keys.get("on"));
    const jobsEntry = keys.get("jobs");
    if (jobsEntry) {
      const jobs = entries(jobsEntry.value, jobsEntry.path);
      for (const job of jobs) gateJob(job);
      gateNeeds(jobs, jobsEntry);
    }
  } else {
    const keys = gateKeys(root, "$", ACTION, "action-key", "action");
    for (const input of entries(keys.get("inputs")?.value, "inputs")) gateKeys(input.value, input.path, ACTION_INPUT, "input-key", "input");
    for (const out of entries(keys.get("outputs")?.value, "outputs")) gateKeys(out.value, out.path, ACTION_OUTPUT, "output-key", "output");
    const runs = keys.get("runs");
    if (runs) {
      const using = entries(runs.value, runs.path).find((x) => x.name === "using");
      const runtime = using && str(using.value);
      if (runtime === "composite") {
        const rk = gateKeys(runs.value, runs.path, RUNS_COMPOSITE, "runs-key", "runs");
        if (rk.has("steps")) gateSteps(rk.get("steps"), COMPOSITE_STEP, "composite-step");
      } else if (runtime !== undefined && NODE_RUNTIMES.has(runtime)) {
        gateKeys(runs.value, runs.path, RUNS_NODE, "runs-key", "runs");
      } else if (using) {
        report(using.node, using.path, "unsupported", "runtime", "action runtime is outside the local static profile", "action.runtime",
          runtime !== undefined && KNOWN_RUNTIMES.has(runtime));
      }
    }
  }
  return { diagnostics, references, callable, inputs, secrets };
}
