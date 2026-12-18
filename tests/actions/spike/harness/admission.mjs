// Shared M0 admission gate for parse.mjs and runner-job.mjs.
//
// The pinned @actions/workflow-parser accepts much more than M0 can enforce:
// it reports conversion errors without failing, and it accepts runs-on
// sequences, group mappings and expressions, any event kind with filters,
// and any local action path. This gate admits only the agreed M0 grammar and
// refuses everything else by path, line, key and reason. It never executes
// workflow content and makes no network request.
import { registerHooks } from "node:module";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

export const PARSER = "@actions/workflow-parser@0.3.62";
export const EXPRESSIONS = "@actions/expressions@0.3.62";

// Keys the M0 experiment can enforce or observe. Anything else is refused by
// name before admission, even on a job whose condition is false.
const M0_KEYS = {
  root: new Set(["name", "on", "jobs"]),
  job: new Set(["runs-on", "needs", "outputs", "strategy", "steps", "if", "name"]),
  strategy: new Set(["matrix"]),
  step: new Set(["name", "id", "run", "uses", "with", "env", "if", "shell", "continue-on-error", "timeout-minutes"]),
};
const M0_LABELS = new Set(["ubuntu-latest"]);
// Triggers the M0 fixtures use, without filters. workflow_dispatch may
// declare string inputs; push takes no configuration.
const M0_EVENTS = new Set(["push", "workflow_dispatch"]);
const M0_DISPATCH_INPUT_KEYS = new Set(["description", "required", "type"]);
const M0_DISPATCH_INPUT_TYPES = new Set(["string"]);
export const REVIEWED_ACTIONS = new Map([
  ["actions/upload-artifact@v4", "ea165f8d65b6e75b540449e92b4886f43607fa02"],
  ["actions/download-artifact@v5", "634f93cb2916e3fdff6788551b99b062d0335ce0"],
  ["actions/checkout@11d5960a326750d5838078e36cf38b85af677262", "11d5960a326750d5838078e36cf38b85af677262"],
  ["actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830", "0057852bfaa89a56745cba8c7296529d2fc39830"],
]);
// The two frozen fixture actions are the only reviewed local references.
export const REVIEWED_LOCAL_ACTIONS = new Set(["./.github/actions/digest-file", "./.github/actions/post-recorder"]);

const NULL_TOKEN = 7;

let hooked = false;

/**
 * Load the pinned parser and expression packages from a node_modules tree.
 * Registers a JSON import-attribute hook once per process, because the
 * published parser imports its schema without one and Node rejects that.
 */
export async function loadEngine(modulesDir) {
  if (!hooked) {
    registerHooks({
      load(url, context, nextLoad) {
        if (url.endsWith(".json")) return nextLoad(url, { ...context, importAttributes: { type: "json" } });
        return nextLoad(url, context);
      },
    });
    hooked = true;
  }
  const load = (p) => import(pathToFileURL(join(modulesDir, p)).href);
  return {
    wp: await load("@actions/workflow-parser/dist/index.js"),
    ex: await load("@actions/expressions/dist/index.js"),
  };
}

/**
 * Parse, convert and gate one workflow.
 *
 * Returns { parsed, template, parse_errors, template_errors, refusals,
 * admitted }. template is undefined when parsing failed. admitted is true
 * only when parsing and conversion report no error and the gate refused
 * nothing. Every refusal is reported, not just the first, so one refused
 * key cannot hide another.
 */
export async function admit(wp, name, content) {
  const parsed = wp.parseWorkflow({ name, content }, new wp.NoOperationTraceWriter());
  const parseErrors = parsed.context.errors.getErrors().map((e) => e.message);
  const refusals = [];
  const refuse = (path, token, reason) =>
    refusals.push({ path, line: token?.line ?? null, key: path.split(".").pop(), reason });

  const isNull = (token) => token?.templateTokenType === NULL_TOKEN;
  const pairs = (token) => {
    const out = [];
    for (let i = 0; i < token.count; i++) {
      const { key, value } = token.get(i);
      out.push({ name: key.toString(), key, value });
    }
    return out;
  };
  const gateMapping = (token, allowed, path) => {
    if (!token || !wp.isMapping(token)) return;
    for (const { name, key } of pairs(token)) {
      if (!allowed.has(name)) refuse(path ? `${path}.${name}` : name, key, "unsupported capability in M0");
    }
  };

  const gateEvents = (on, onKey) => {
    if (!wp.isMapping(on)) {
      refuse("on", onKey, "on must be a mapping of supported events in M0");
      return;
    }
    for (const { name, key, value } of pairs(on)) {
      const path = `on.${name}`;
      if (!M0_EVENTS.has(name)) {
        refuse(path, key, `event ${name} is not supported in M0`);
        continue;
      }
      if (isNull(value)) continue;
      if (!wp.isMapping(value)) {
        refuse(path, key, `event ${name} must be empty or a mapping in M0`);
        continue;
      }
      for (const option of pairs(value)) {
        if (name === "workflow_dispatch" && option.name === "inputs") gateDispatchInputs(option.value, `${path}.inputs`, option.key);
        else refuse(`${path}.${option.name}`, option.key, `event option ${option.name} is not supported in M0`);
      }
    }
  };
  const gateDispatchInputs = (inputs, path, inputsKey) => {
    if (!wp.isMapping(inputs)) {
      refuse(path, inputsKey, "workflow_dispatch inputs must be a mapping in M0");
      return;
    }
    for (const input of pairs(inputs)) {
      const ip = `${path}.${input.name}`;
      if (!wp.isMapping(input.value)) {
        refuse(ip, input.key, "workflow_dispatch input must be a mapping in M0");
        continue;
      }
      gateMapping(input.value, M0_DISPATCH_INPUT_KEYS, ip);
      const type = input.value.find("type");
      if (type && !(wp.isString(type) && M0_DISPATCH_INPUT_TYPES.has(type.value)))
        refuse(`${ip}.type`, type, "only string workflow_dispatch inputs are supported in M0");
    }
  };

  const gateRunsOn = (job, jp, jobKey) => {
    const runsOn = job.find("runs-on");
    if (!runsOn) refuse(`${jp}.runs-on`, jobKey, "runs-on is required in M0");
    else if (!wp.isString(runsOn)) refuse(`${jp}.runs-on`, runsOn, "runs-on must be one literal mapped label in M0");
    else if (!M0_LABELS.has(runsOn.value)) refuse(`${jp}.runs-on`, runsOn, `label ${runsOn.value} has no mapped pool`);
  };

  const gateUses = (step, sp) => {
    const uses = wp.isMapping(step) ? step.find("uses") : undefined;
    if (!uses) return;
    if (!wp.isString(uses)) refuse(`${sp}.uses`, uses, "uses must be a literal reviewed reference in M0");
    else if (uses.value.startsWith("./")) {
      if (!REVIEWED_LOCAL_ACTIONS.has(uses.value))
        refuse(`${sp}.uses`, uses, `local action ${uses.value} is not a reviewed fixture action`);
    } else if (!REVIEWED_ACTIONS.has(uses.value))
      refuse(`${sp}.uses`, uses, `${uses.value} has no reviewed mapping and no network lookup is allowed`);
  };

  const gateJob = (key, job) => {
    const jp = `jobs.${key.toString()}`;
    gateMapping(job, M0_KEYS.job, jp);
    if (!wp.isMapping(job)) return;
    const strategy = job.find("strategy");
    gateMapping(strategy, M0_KEYS.strategy, `${jp}.strategy`);
    const matrix = strategy && wp.isMapping(strategy) ? strategy.find("matrix") : undefined;
    if (matrix && wp.isMapping(matrix)) {
      for (const { name, key: mk } of pairs(matrix)) {
        if (name === "include" || name === "exclude" || matrix.count > 1)
          refuse(`${jp}.strategy.matrix.${name}`, mk, "only a single matrix dimension is supported in M0");
      }
    }
    gateRunsOn(job, jp, key);
    const steps = job.find("steps");
    if (steps && wp.isSequence(steps)) {
      for (let s = 0; s < steps.count; s++) {
        const step = steps.get(s);
        gateMapping(step, M0_KEYS.step, `${jp}.steps[${s}]`);
        gateUses(step, `${jp}.steps[${s}]`);
      }
    }
  };

  const root = parsed.value;
  gateMapping(root, M0_KEYS.root, "");
  if (root && wp.isMapping(root)) {
    for (const { name, key, value } of pairs(root)) {
      if (name === "on") gateEvents(value, key);
      if (name === "jobs" && wp.isMapping(value)) for (const job of pairs(value)) gateJob(job.key, job.value);
    }
  }

  const template = parseErrors.length
    ? undefined
    : await wp.convertWorkflowTemplate(parsed.context, parsed.value, undefined, { errorPolicy: 0 });
  const templateErrors = (template?.errors ?? []).map((e) => e.Message);
  return {
    parsed,
    template,
    parse_errors: parseErrors,
    template_errors: templateErrors,
    refusals,
    admitted: parseErrors.length === 0 && templateErrors.length === 0 && refusals.length === 0,
  };
}
